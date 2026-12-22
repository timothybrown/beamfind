"""Scope status on the simulated Tek, through the server and its worker."""

import json

import pytest
import test_server as srv
from scope.bench import read, scope_bench  # noqa: F401 - bench fixture
from scope.test_setups import mixed_bench

from beamfind.catalog.scpi import parse, render
from beamfind.effects import Effect
from beamfind.instruments.tek_mso2000 import PROBE_COMP

pytestmark = pytest.mark.anyio


async def test_status_describes_when_edge_fields_are_absent(bench):
    async with bench() as (client, *_):
        tools = {t.name: t for t in (await client.list_tools()).tools}
        description = " ".join(tools["scope_status"].description.split())
        assert "source, slope and level_v" in description
        assert "omitted unless the trigger type reads as edge" in description


@pytest.mark.parametrize(
    "wire,reply",
    [("DATa:ENCdg?", "RIB"), *((f"CH{x}:POSition?", "0.0E+0") for x in range(1, 5))],
)
async def test_december_19_direct_queries(bench, wire, reply):
    async with bench() as (client, sim, tap, _app, _clock):
        for channel in sim.channels.values():
            channel.position = 0.0  # centre the traces as in the probe
        result = await client.call_tool(
            "command_query", {"instrument": "scope", "command": wire}
        )
        assert not result.is_error, srv.text(result)
        assert wire in tap.received
        assert result.structured_content["reply"] == reply


async def test_status_reads_every_section(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        spec = app.registry.get("scope_status")
        assert spec.effect is Effect.PASSIVE and spec.read_only and not spec.marked
        assert spec.output_model.__name__ == "ScopeStatus"
        ch = sim.channels["CH2"]
        ch.on, ch.scale, ch.offset, ch.coupling = True, 0.25, -0.2, "AC"
        ch.gain, ch.bandwidth, ch.trigger_level = 0.1, 20e6, 0.125
        sim.trigger_source, sim.slope = "CH2", "FALL"
        sim.acq_mode, sim.num_avg, sim.numacq = "AVE", 64, 5
        status = await read(client)
        assert status["model"] == "MSO2024B" and status["firmware"] == "v1.56"
        assert status["health"] == "ok" and any(
            "trigger_state" in n for n in status["notices"]
        )
        assert status["running"] is False and status["trigger_state"] == "saved"
        assert set(status["channels"]) == set(sim.channel_names)
        assert status["channels"]["CH2"] == {
            "enabled": True,
            "volts_per_div": 0.25,
            "offset_v": -0.2,
            "coupling": "ac",
            "probe_ratio": 10.0,
            "probe_type": "No Probe Detected",
            "bandwidth_limit": "20mhz",
        }
        assert status["timebase"] == {
            "seconds_per_div": 0.04,
            "delay_on": True,
            "delay_s": 0.0,
            "record_length_actual": 125_000,
            "record_length_nominal": 100_000,
        }
        assert status["trigger"] == {
            "type": "edge",
            "mode": "auto",
            "source": "CH2",
            "slope": "falling",
            "level_v": 0.125,
            "holdoff_s": 20e-9,
        }
        assert status["acquisition"] == {
            "running": False,
            "mode": "average",
            "averages": 64,
            "numacq": 5,
        }
        assert status["outputs"] == [PROBE_COMP]
        assert status["last_capture_id"] is status["saved_setup_id"] is None


async def test_scope_freeze_notice(tmp_path):
    async with mixed_bench(tmp_path) as (app, _, _, client):
        app._freeze(OSError("failed after rename"))
        result = await client.call_tool("scope_status", {})
    assert not result.is_error
    assert app.frozen_notice() in result.structured_content["notices"]


async def test_notice_in_three_places_only(bench):
    async with bench(firmware="v1.60") as (_client, sim, _tap, app, _clock):
        session = srv.current_session.get()
        notice = app.drivers["scope"].untested(app.workers["scope"].state.identity)
        assert notice is not None
        async with srv.connected(app, "legacy", session) as client:
            for reconnect in (False, True):
                if reconnect:
                    sim.power_cycle()
                args = {"instrument": "scope", "command": "CH1:SCAle?"}
                first = await client.call_tool("command_query", args)
                later = await client.call_tool("command_query", args)
                status = await client.call_tool("scope_status")
                bench = await client.call_tool("bench_status")
                configure = await client.call_tool("scope_configure", {"run": False})
                for result in (first, later, status, bench, configure):
                    assert not result.is_error, srv.text(result)
                assert first.structured_content["notes"].count(notice) == 1
                assert status.structured_content["notices"].count(notice) == 1
                [unit] = bench.structured_content["units"]
                assert unit["notices"].count(notice) == 1
                for result in (first, status, bench):
                    assert json.dumps(result.structured_content).count(notice) == 1
                for result in (later, configure):
                    assert notice not in srv.text(result)
                    assert notice not in json.dumps(result.structured_content)


async def test_two_channel_model_lists_two(bench):
    async with bench(model="DPO2002B", channels=2) as (client, _sim, tap, _app, _clock):
        status = await read(client)
        assert set(status["channels"]) == {"CH1", "CH2"}
        assert any("DPO2002B" in n for n in status["notices"])
        assert not any("CH3" in w or "CH4" in w for w in tap.received)


async def test_status_sends_only_verified_queries(bench):
    async with bench() as (client, sim, tap, app, _clock):
        sim.trigger_source = "CH3"
        sim.channels["CH3"].on = False
        start = len(tap.received)
        await read(client)
        sent = tap.received[start:]
        assert sent[0] == "HEADer OFF" and sent.count("HEADer OFF") == 1
        assert sent[-2:] == ["*ESR?", "ALLEv?"]
        assert sent.count("ACQuire:STATE?") == 1
        assert sent.count("TRIGger:STATE?") == 1
        for wire in tap.received:
            if wire == "HEADer OFF":  # Design §9 framing, including start-up
                continue
            parsed = parse(app.catalogs["scope"], wire)
            assert parsed.kind == "query" and parsed.form.verified_on_bench
            assert render(parsed.form, parsed.args) == wire
            assert not wire.upper().startswith(("WFMO", "WAVF"))
        assert not app.leases.is_held("scope")
        assert not app.drivers["scope"].setups.list("scope")


@pytest.mark.parametrize(
    "word,kind",
    [
        ("VID", "video"),
        ("PULS", "pulse"),
        ("LOG", "logic"),
        ("BUS", "bus"),
        ("ODD", None),
    ],
)
async def test_non_edge_trigger_reported_as_such(bench, word, kind):
    async with bench() as (client, sim, tap, _app, _clock):
        sim.trigger_type, sim.trigger_source = word, "CH1"
        start = len(tap.received)
        trigger = (await read(client))["trigger"]
        assert trigger["type"] == kind and trigger["mode"] == "auto"
        assert not {"source", "slope", "level_v"}.intersection(trigger)
        assert not any(":EDGE:" in w or ":LEVel:" in w for w in tap.received[start:])


async def test_bench_status_shows_the_compact_snapshot_and_no_outputs(bench):
    async with bench() as (client, sim, tap, app, clock):
        start = len(tap.received)
        [unit] = (await read(client, "bench_status"))["units"]
        assert len(tap.received) == start
        assert unit["outputs"] == {}
        snap = unit["snapshot"]
        assert snap == {
            "observed_at": unit["observed_at"],
            "running": False,
            "trigger_state": "saved",
            "enabled_channels": {ch: state.on for ch, state in sim.channels.items()},
        }
        clock.sleep(2)
        sim.channels["CH1"].on = True
        sim.trigger_mode, sim.trigger_source = "NORM", "CH1"
        sim.press_single()
        clock.sleep(3)  # beyond the stale state and the pre-trigger fill
        assert sim.trigger_state == "READY"
        worker = app.workers["scope"]
        worker.schedule_background(
            "watch", lambda ctx: True, interval_s=60, deadline_s=1
        )
        status = await read(client)
        assert sim.running and sim.stop_after == "SEQ"
        assert worker.background_scheduled("watch")
        assert status["running"] is True and status["trigger_state"] == "ready"
        [after] = (await read(client, "bench_status"))["units"]
        assert after["observed_at"] > unit["observed_at"]
        assert after["snapshot"]["running"] is True
        assert after["snapshot"]["trigger_state"] == "ready"
        assert after["snapshot"]["enabled_channels"]["CH1"] is True


async def test_unread_states_stay_unknown_in_both_snapshots(bench):
    def rewrite(wire):
        if wire in {"SELect:CH2?", "ACQuire:STATE?", "TRIGger:STATE?"}:
            return lambda _: b"OTHER\n"

    async with bench(rewrite=rewrite) as (client, sim, _tap, _app, _clock):
        for at_start in (True, False):
            if not at_start:
                status = await read(client)
                assert status["channels"]["CH2"]["enabled"] is None
                assert status["running"] is status["acquisition"]["running"] is None
                assert status["trigger_state"] == "unknown"
            [unit] = (await read(client, "bench_status"))["units"]
            snap = unit["snapshot"]
            assert snap["enabled_channels"]["CH2"] is None
            assert snap["enabled_channels"]["CH1"] is sim.channels["CH1"].on
            assert snap["running"] is None and snap["trigger_state"] == "unknown"
            assert unit["health"] == "ok"


async def test_garbled_settings_are_not_read(bench):
    async with bench() as (client, sim, tap, _app, _clock):

        def rewrite(wire):
            if wire not in {"*ESR?", "ALLEv?", "TRIGger:A:TYPe?"}:
                return lambda _: b"?GARBLED?\n"

        tap.rewrite = rewrite
        status = await read(client)
        assert status["health"] == "ok"
        assert status["running"] is None and status["trigger_state"] == "unknown"
        for settings in [
            *status["channels"].values(),
            status["timebase"],
            status["acquisition"],
        ]:
            assert settings and all(v is None for v in settings.values())
        assert status["trigger"].pop("type") == "edge"
        assert all(v is None for v in status["trigger"].values())
        assert not any(":LEVel:" in w for w in tap.received)
        sim.trigger_source = "CH1"
        tap.rewrite = lambda wire: (lambda _: b"BAD\n") if ":LEVel:" in wire else None
        trigger = (await read(client))["trigger"]
        assert trigger["source"] == "CH1" and trigger["level_v"] is None


async def test_lost_status_reply_ends_io_on_that_connection(bench):
    async with bench(reauthorize_recovers=False) as (client, sim, tap, _app, _clock):
        connection = sim.connection
        sent = []

        def record(wire):
            if sim.connection == connection:
                sent.append(wire)

        tap.before = record
        tap.drop = lambda wire: wire == "CH2:OFFSet?"
        result = await client.call_tool("scope_status", {})
        assert result.is_error
        assert sent[-1] == "CH2:OFFSet?"
        assert "CH2:OFFSet?" in srv.text(result)
        assert not any(e.kind in ("clear", "read_stb") for e in sim.log)


async def test_status_names_the_latest_capture_but_no_manual_setup(bench):
    async with bench() as (client, sim, _tap, app, clock):
        await read(client, "scope_setup_snapshot")
        clock.sleep(1)
        await read(client, "scope_setup_snapshot")
        for unit in ("scope", "scope", "other"):
            clock.sleep(1)
            with app.capture_store.stage() as stage:
                record = stage.publish(
                    unit=unit,
                    model=sim.model,
                    firmware=sim.firmware,
                    taken_wall=clock.wall(),
                    session_public_id="session-a",
                    label="triggered",
                    bracket=None,
                    stimulus=None,
                    numacq=1,
                    averages=None,
                    settings={},
                    notes=[],
                    warnings=[],
                )
            if unit == "scope":
                latest = record.id
        status = await read(client)
        assert status["saved_setup_id"] is None
        assert status["last_capture_id"] == latest


async def test_unavailable_stores_leave_the_readings_intact(bench, monkeypatch):
    async with bench() as (client, sim, _tap, app, _clock):

        def fail(unit):
            raise OSError("unreadable directory")

        await change_scale(client)
        monkeypatch.setattr(app.drivers["scope"].setups, "get", fail)
        app.capture_store = None
        status = await read(client)
        assert status["saved_setup_id"] is status["last_capture_id"] is None
        assert status["channels"]["CH1"]["enabled"] is sim.channels["CH1"].on
        assert any("setup" in n for n in status["notices"])
        assert any("capture" in n for n in status["notices"])


@pytest.mark.parametrize("wire", ["*ESR?", "ALLEv?"])
async def test_status_reports_quarantine_during_error_collection(bench, wire):
    async with bench(reauthorize_recovers=False) as (client, _sim, tap, _app, _clock):
        tap.rewrite = lambda text: (lambda _: b"BAD\n") if text == wire else None
        # Leave the scope quarantined by losing the reset link's identity reply.
        tap.drop = lambda text: text == "*IDN?"
        result = await client.call_tool("scope_status", {})
        assert result.is_error and "retry" in srv.text(result)
        assert "error queue" in srv.text(result) and "quarantined" in srv.text(result)
        assert "This call returns no readings" in srv.text(result)
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["health"] == "quarantined" and unit["snapshot"] is None


async def change_scale(client):
    result = await client.call_tool(
        "command_set", {"instrument": "scope", "command": "CH1:SCAle 0.25"}
    )
    assert not result.is_error, srv.text(result)


@pytest.mark.parametrize("after", ["manual", "expired", "new lease", "released"])
async def test_status_names_only_the_live_leases_setup(bench, after):
    async with bench() as (client, _sim, _tap, app, clock):
        await change_scale(client)
        store = app.drivers["scope"].setups
        [original] = store.list("scope")
        assert original.reason == "before the first change"
        assert (await read(client))["saved_setup_id"] == original.id
        if after == "manual":
            clock.sleep(1)
            manual = (await read(client, "scope_setup_snapshot"))["setup"]
            assert store.get(original.id)[1] != store.get(manual["id"])[1]
        elif after == "released":
            result = await client.call_tool("bench_release", {"instruments": ["scope"]})
            assert not result.is_error
        else:
            clock.sleep(181)
            assert not app.leases.is_held("scope")
            if after == "new lease":
                result = await client.call_tool(
                    "bench_reserve",
                    {
                        "instruments": ["scope"],
                        "minutes": 5,
                        "label": "A",
                        "purpose": "read",
                    },
                )
                assert not result.is_error
        status = await read(client)
        assert status["saved_setup_id"] == (original.id if after == "manual" else None)


async def test_expiry_during_store_read_cannot_leave_a_stale_setup(bench, monkeypatch):
    async with bench() as (client, _sim, _tap, app, clock):
        await change_scale(client)
        listing = app.capture_store.list

        def delayed(**kwargs):
            clock.sleep(181)
            return listing(**kwargs)

        monkeypatch.setattr(app.capture_store, "list", delayed)
        assert (await read(client))["saved_setup_id"] is None


@pytest.mark.parametrize("wire", ["*ESR?", "ALLEv?"])
async def test_recovery_during_status_discards_the_old_readings(bench, wire):
    async with bench() as (client, sim, tap, app, clock):
        sim.trigger_mode, sim.trigger_source = "NORM", "LINE"
        sim.press_single()
        clock.sleep(1.5)
        assert sim.running
        state = app.workers["scope"].state
        old = state.generation
        tap.drop = lambda text: text == wire and state.generation == old
        result = await client.call_tool("scope_status", {})
        assert state.generation > old and state.health == "ok"
        assert not sim.running and state.snapshot is None
        assert result.is_error and result.structured_content is None
        message = srv.text(result)
        assert "This call returns no readings" in message
        assert (
            "retry" in message
            and wire in message
            and "back in service on connection" in message
        )
        fresh = await read(client)
        assert fresh["running"] is fresh["acquisition"]["running"] is False


@pytest.mark.parametrize("wire", ["*ESR?", "ALLEv?"])
async def test_retry_refusal_when_the_cached_readings_survive(bench, monkeypatch, wire):
    async with bench() as (client, sim, tap, app, clock):
        sim.trigger_mode, sim.trigger_source = "NORM", "LINE"
        sim.press_single()
        clock.sleep(1.5)
        assert sim.running
        tap.drop = lambda text: text == wire
        # The simulated USB node never comes back, so no open clears the cache.
        monkeypatch.setattr(app.workers["scope"]._usb, "has_node", lambda device: False)
        result = await client.call_tool("scope_status", {})
        assert result.is_error and result.structured_content is None
        assert not sim.running
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["health"] == "quarantined" and not unit["connected"]
        assert unit["snapshot"]["running"] is True
        message = srv.text(result)
        assert "retry" in message and wire in message and "error queue" in message
        assert "This call returns no readings" in message
        assert "discarded" not in message


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("compact", [False, True])
async def test_stale_ready_is_qualified_in_both_views(bench, restart, compact):
    async with bench() as (client, sim, _tap, _app, clock):
        sim.trigger_mode, sim.trigger_source = "NORM", "CH1"
        sim.press_single()
        clock.sleep(3)
        assert sim.trigger_state == "READY"
        if restart:
            sim.press_single()
            clock.sleep(0.6)
            assert sim._acquiring.phase == "ARMED"
        else:
            sim.press_stop()
            assert not sim.running
        assert sim.trigger_state == "READY"
        status = await read(client)
        if compact:
            [unit] = (await read(client, "bench_status"))["units"]
            view, notices = unit["snapshot"], unit["notices"]
        else:
            view, notices = status, status["notices"]
        assert view["running"] is restart
        assert view["trigger_state"] == "ready"
        [warning] = [n.lower() for n in notices if "trigger_state" in n]
        assert "stopped" in warning and "meaningless" in warning
        assert "previous" in warning and "1.4" in warning and "run" in warning
        assert "ready" in warning and "alone" in warning


@pytest.mark.parametrize(
    "wire,reply",
    [
        ("*ESR?", b"0\x85"),
        ("*ESR?", b"256"),
        ("ALLEv?", b'0,"None"\xa0'),
        ("ALLEv?", b':ALLE\x850,"None"'),
        ("ALLEv?", b'0\x1c,"None"'),
        ("ALLEv?", b'0,"None"\x85,401,"Power on"'),
        ("ALLEv?", b'0,"No\x85events"'),
    ],
)
async def test_bad_error_reply_poisons_before_any_more_io(bench, wire, reply):
    async with bench() as (client, sim, tap, _app, _clock):
        old = sim.connection
        sent = []
        tap.before = lambda text: sent.append((sim.connection, text))
        tap.rewrite = lambda text: (lambda _: reply + b"\n") if text == wire else None
        result = await client.call_tool("scope_status", {})
        assert [text for conn, text in sent if conn == old][-1] == wire
        assert result.is_error and "error queue" in srv.text(result)
        assert sim.connection > old


@pytest.mark.parametrize("wire,limit", [("*ESR?", 256), ("ALLEv?", 65536)])
@pytest.mark.parametrize("extra", [b"\x85", b" "])
async def test_complete_error_reply_over_cap_poisons_the_connection(
    bench, wire, limit, extra
):
    async with bench() as (client, sim, tap, _app, _clock):
        old = sim.connection
        sent = []
        tap.before = lambda text: sent.append((sim.connection, text))
        # EOM on the transport's one extra byte. Even a reply that would
        # otherwise parse must be refused when it exceeds the query's cap.
        prefix = b"0" if wire == "*ESR?" else b'0,"Empty"'
        reply = prefix.ljust(limit - 1) + extra + b"\n"
        tap.rewrite = lambda text: (lambda _: reply) if text == wire else None
        result = await client.call_tool("scope_status", {})
        assert "error queue" in srv.text(result) and "byte cap" in srv.text(result)
        assert [text for conn, text in sent if conn == old][-1] == wire
        tap.rewrite = None
        start = len(sent)
        await read(client)
        assert all(conn != old for conn, _ in sent[start:])
        assert sim.connection > old
        assert result.is_error and "retry" in srv.text(result)


async def test_direct_write_drops_the_previous_bench_snapshot(bench):
    async with bench() as (client, _sim, _tap, _app, _clock):
        await read(client)
        result = await client.call_tool(
            "command_set", {"instrument": "scope", "command": "SELect:CH2 ON"}
        )
        assert not result.is_error, srv.text(result)
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["snapshot"] is unit["observed_at"] is None
        await read(client)
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["snapshot"]["enabled_channels"]["CH2"] is True


@pytest.mark.parametrize("bad", [False, True])
async def test_direct_gain_write_observes_the_same_probe_limit(bench, bad):
    async with bench() as (client, sim, tap, *_rest):
        sim.channels["CH1"].probe_type = "TPP0101"
        if bad:
            tap.rewrite = lambda w: (
                (lambda _: b"?\n") if w == "CH1:PRObe:ID:TYPE?" else None
            )
        result = await client.call_tool(
            "command_set", {"instrument": "scope", "command": "CH1:PRObe:GAIN 0.1"}
        )
        assert result.is_error
        assert ("couldn't read" if bad else "TPP0101") in srv.text(result)
        assert "SET?" not in tap.received
        assert not any(w.startswith("CH1:PRObe:GAIN ") for w in tap.received)


async def test_gain_is_internal_and_published_fields_match_results(bench):
    async with bench() as (client, *_):
        schemas = {t.name: t.output_schema for t in (await client.list_tools()).tools}
        status = await read(client)
        schema = schemas["scope_status"]
        assert schema["properties"].keys() == status.keys()
        channel = status["channels"]["CH1"]
        assert "probe_ratio" in channel and "probe_gain" not in channel
        for name, reading in [
            ("ChannelSettings", channel),
            ("Timebase", status["timebase"]),
            ("TriggerSettings", status["trigger"]),
            ("AcquisitionSettings", status["acquisition"]),
        ]:
            assert schema["$defs"][name]["properties"].keys() == reading.keys()

        result = await client.call_tool("scope_configure", {"run": True})
        assert not result.is_error, srv.text(result)
        change = result.structured_content
        schema = schemas["scope_configure"]
        assert "digital" not in change
        assert schema["properties"].keys() - {"digital"} == change.keys()
        assert schema["$defs"]["Setting"]["properties"].keys() == change["run"].keys()
        result = await client.call_tool(
            "scope_configure",
            {
                "run": True,
                "digital": {"lines": {"D0": {"enabled": True}}},
            },
        )
        assert not result.is_error, srv.text(result)
        change = result.structured_content
        assert schema["properties"].keys() == change.keys()
        assert schema["$defs"]["Setting"]["properties"].keys() == change["run"].keys()


@pytest.mark.parametrize("model", ["DPO2024B", "MSO2024B"])
async def test_configure_omits_empty_digital(bench, model):
    async with bench(model=model) as (client, *_):
        args = [{}, {"channels": {"CH1": {"enabled": True}}}]
        if model == "MSO2024B":
            args.extend(
                [{"digital": {}}, {"digital": {"lines": {"D0": {}}}, "run": False}]
            )
        for request in args:
            result = await client.call_tool("scope_configure", request)
            assert not result.is_error, srv.text(result)
            assert "digital" not in result.structured_content


async def test_digital_status_with_no_lines_on_and_unknown_readings(bench):
    async with bench() as (client, sim, tap, *_):
        sim.time_scale = 1e-6
        digital = (await read(client))["digital"]
        assert digital == {
            "record_length": 100000,
            "sample_rate_hz": 1e9,
            "lines": {
                f"D{i}": {"enabled": False, "label": "", "threshold_v": 1.4}
                for i in range(16)
            },
        }
        sim.lines["D8"].on = True
        sim.lines["D8"].label = "clk"
        sim.trigger_source = "D8"
        bad = {
            "D1:LABel?",
            "D1:THREshold?",
            "SELect:D1?",
            "HORizontal:DIGital:RECOrdlength:MAIN?",
        }
        tap.rewrite = lambda w: (lambda _: b"bad\n") if w in bad else None
        result = await read(client)
        assert result["digital"]["lines"]["D1"] == {
            "enabled": None,
            "label": None,
            "threshold_v": None,
        }
        assert result["digital"]["lines"]["D8"] == {
            "enabled": True,
            "label": "clk",
            "threshold_v": 1.4,
        }
        assert result["digital"]["record_length"] is None
        assert result["trigger"]["level_v"] == 1.4


async def test_digital_label_and_selection_spellings(bench):
    async with bench() as (client, _, tap, *_):
        replies = {
            "SELect:D0?": b"ON\n",
            "SELect:D1?": b"OFF\n",
            "D0:LABel?": b"'clk''s'\n",
            "D1:LABel?": b"''\n",
        }
        tap.rewrite = lambda w: (lambda _: replies[w]) if w in replies else None
        lines = (await read(client))["digital"]["lines"]
        assert lines["D0"]["enabled"] is True
        assert lines["D1"]["enabled"] is False
        assert lines["D0"]["label"] == "clk's"
        assert lines["D1"]["label"] == ""


async def test_logic_status_active_conditions_and_spellings(bench):
    async with bench() as (client, sim, tap, app, _):
        sim.trigger_type = "LOGIC"
        sim.logic_inputs.update(D8="HIGH", D11="LOW")
        sim.logic_clock = "NONE"
        common = {"mode": "auto", "holdoff_s": 20e-9}
        for word, when in [
            ("TRU", "true"),
            ("TRUE", "true"),
            ("MORETHAN", "longer_than 8e-09"),
            ("LESST", "shorter_than 8e-09"),
            ("LESSTHAN", "shorter_than 8e-09"),
        ]:
            sim.logic_when = word
            assert (await read(client))["trigger"] == common | {
                "type": "pattern",
                "pattern": "D8=high D11=low",
                "when": when,
            }
        sim.logic_clock = "D8"
        sim.logic_when = "TRU"
        for word, edge in [
            ("RISE", "rising"),
            ("RIS", "rising"),
            ("FALL", "falling"),
            ("EIT", "either"),
            ("EITHER", "either"),
        ]:
            sim.logic_edge = word
            assert (await read(client))["trigger"] == common | {
                "type": "state",
                "pattern": "D11=low",
                "clock": "D8 " + edge,
            }
        for wire in tap.received:
            if "?" in wire:
                parsed = parse(app.catalogs["scope"], wire)
                assert (
                    parsed.form.verified_on_bench
                    and render(parsed.form, parsed.args) == wire
                )


async def test_logic_status_does_not_invent_a_pattern(bench):
    async with bench() as (client, sim, _, *_):
        sim.trigger_type = "LOG"
        sim.logic_inputs["D2"] = "HIGH"
        for attr, value in [
            ("logic_class", "SETHOLD"),
            ("logic_function", "OR"),
            ("logic_when", "EQUAL"),
            ("logic_clock", "CH1"),
            ("logic_channels", {"CH1": "LOW", "CH2": "X", "CH3": "X", "CH4": "X"}),
        ]:
            old = getattr(sim, attr)
            setattr(sim, attr, value)
            assert (await read(client))["trigger"] == {
                "type": "logic",
                "mode": "auto",
                "holdoff_s": 20e-9,
            }
            setattr(sim, attr, old)


@pytest.mark.parametrize(
    "command",
    [
        "TRIG:A:LOGI:CLA?",
        "TRIG:A:LOGI:INP:CH1 X",
        "TRIG:A:LOGI:INP:CH2?",
        "TRIG:A:TYP LOG",
        "TRIG:A:LOGI:INP:CLOC:SOU NON",
    ],
)
async def test_dpo_refuses_direct_logic_before_any_logic_io(bench, command):
    async with bench(model="DPO2002B", channels=2) as (client, _, tap, *_):
        tap.received.clear()
        tool = "command_query" if command.endswith("?") else "command_set"
        result = await client.call_tool(
            tool, {"instrument": "scope", "command": command}
        )
        assert result.is_error and "DPO2002B" in srv.text(result)
        assert all("LOGI" not in w and w != "SET?" for w in tap.received)
