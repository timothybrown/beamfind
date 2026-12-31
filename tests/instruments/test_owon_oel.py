"""The OEL1520's adapter for the load class's checks."""

from dataclasses import replace
from pathlib import Path

import pytest

from beamfind.config import ChannelLimit, load_bench_bytes
from beamfind.instruments.base import ToolError
from beamfind.instruments.owon_oel import OwonOELFamily
from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.transports import discovery
from beamfind.transports.base import TransportError
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.owon_oel import OwonOELTransport
from tests.load.conformance import CHECKS, Adapter, Numbers, load_rig, run_conformance
from tests.test_server import text

# The adapter's bench file entry.
LOAD = """[units.load]
driver = "owon_oel"
usb_port = "1-2"
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21

[units.load.limits.INPUT]
volts = 30
amps = 2
watts = "none"

[units.load.wiring]
INPUT = "supply CH1"
"""

ADAPTER = Adapter(
    family=OwonOELFamily,
    make_sim=SimOwonOEL,
    bench=LOAD,
    identify="*IDN?",
    remote="SYST:REM",
    local="SYST:LOC",
    input="INP?",
    off="INP 0",
    measure="MEAS:ALL:INFO?",
    mode="FUNC?",
    setpoints={"cc": "CURR?", "cv": "VOLT?", "cp": "POW?", "cr": "RES?"},
    levels={"volts": "VOLT:PROT?", "amps": "CURR:PROT?", "watts": "POW:PROT?"},
    sense="SYST:SENS?",
    short="INP:SHOR?",
    program="MODE?",
    select={"cc": "FUNC CURR", "cv": "FUNC VOLT", "cr": "FUNC RES", "cp": "FUNC POW"},
    set_value={"cc": "CURR 2", "cv": "VOLT 30", "cr": "RES 0.05", "cp": "POW 300"},
    refused=b"ERR\n",
    switch_short=lambda sim: sim.panel_short(),
    trip_reply=b"5.000,0.100,0.500,OFF,ON,OFF\n",
    trips_reply=b"5.000,0.000,0.000,ON,OFF,ON\n",
    clear_reply=b"5.000,0.000,0.000,OFF,OFF,OFF\n",
    unread_flag=b"5.000,0.000,0.000,OFF,?,OFF\n",
    zero_level=b"0.000\n",
    low_level=b"1.000\n",
    on_reply=b"ON\n",
    off_reply=b"OFF\n",
    local_reply=b"\n",
    not_off=(b"0\n", b"1\n", b"off\n", b"OFF OFF\n", b"ERR\n", b"\xff\n"),
    spoiled=b"CH1 Output_Fault_Code 8OFF\n",
    never_replies=(
        b"ERR\n",
        b"CH1 Output_Fault_Code 8",
        b"CH1 Output_Fault_Code 8\n",
    ),
    setting=("current", {"amps": 0.5}),
    setting_wire="CURR 0.5",
    query="FUNC?",
    on_off=lambda sim: sim.panel_on_off(),
    take_panel=lambda sim: sim.panel_shift_on_off(),
    restart=lambda sim: sim.power_cycle(),
    switch_off=lambda sim: sim.switch_off(),
    switch_on=lambda sim: sim.switch_on(),
    lose_reply=lambda sim: sim.lose_next_reply(),
    is_remote=lambda sim: sim.remote,
    panel_stop=(
        "If the lock icon shows, press SHIFT, then On/Off. Then press On/Off once if"
        " the screen shows ON. If unsure, disconnect the source."
    ),
    other_model=lambda sim: setattr(sim, "model", "OEL8512"),
    other_stop=(
        "Hold LOCK until the panel unlocks. Then press On/Off once if the screen shows"
        " ON. If unsure, disconnect the source."
    ),
    clear="a wait for quiet on the load's serial port",
    on="INP 1",
    set_number={
        "cc": "CURR {}",
        "cv": "VOLT {}",
        "cr": "RES {}",
        "cp": "POW {}",
        "volts": "VOLT:PROT {}",
        "amps": "CURR:PROT {}",
        "watts": "POW:PROT {}",
    },
    set_source=lambda sim, volts, amps: sim.set_source(volts, amps),
    other_mode=b"voltage\n",
    program_reply=b"3\n",
    numbers=Numbers(
        watts=300,
        volts_step=0.001,
        ohms=(0.05, 7500),
        ohms_step="0.01",
        past_ohms=(0.04, 7500.01),
        off_an_ohms_step="0.055",
        few_amps=(5000, 0.001, 0.002),
        levels={"volts": 155, "amps": 22, "watts": 320},
        setpoints={"cc": 0, "cv": 0, "cr": 1000, "cp": 0},
    ),
)


@pytest.mark.anyio
@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path):
    await run_conformance(ADAPTER, tmp_path=tmp_path, only=check)


def test_firmware_comes_from_fv():
    parse = OwonOELFamily.parse_firmware
    assert parse("FV:V1.5.0") == "V1.5.0"
    for bad in ("V1.5.0", "FV:", "FV: V1.5.0", "fv:V1.5.0"):
        assert parse(bad) is None


def test_the_rows_and_their_ratings():
    # Compact user manual pp. 3, 37–38 and OEL85 user manual pp. 3, 47–54.
    rows = {row.idn_model: row for row in OwonOELFamily.models}
    assert len(rows) == 21
    for volts in (150, 300, 600):
        for amps in (15, 20, 30):
            row = rows[f"OEL{volts // 10}{amps}"]
            assert (row.volts, row.amps, row.watts) == (
                volts,
                amps,
                150 if amps == 15 else 300,
            )
            assert row.profile == "compact"
            assert row.ohms_range == (0.05, 7500)
            assert row.amps_step == row.volts_step == row.watts_step == 0.001
            assert row.ohms_step == 0.01
    for i, (amps, watts) in enumerate(((20, 200), (40, 400), (40, 500), (80, 1000)), 1):
        for suffix, volts in (("", 150), ("B", 300), ("C", 600)):
            row = rows[f"OEL851{i}{suffix}"]
            assert (row.volts, row.amps, row.watts) == (volts, amps, watts)
            assert row.profile == "oel85" and row.ohms_range is None
            assert (
                row.amps_step
                is row.volts_step
                is row.watts_step
                is row.ohms_step
                is None
            )
    assert [row.idn_model for row in rows.values() if row.name_seen] == ["OEL1520"]


@pytest.mark.anyio
async def test_unchecked_models_and_firmware_get_the_notice(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as r:
        assert r.driver.untested(r.state.identity) is None
        for model, firmware in (("OEL1515", "V1.5.0"), ("OEL1520", "V1.6.0")):
            await r.unplug()
            r.sim.model, r.sim.firmware = model, firmware
            first = await r.tool("load_status")
            assert not first.is_error, text(first)
            notice = r.driver.untested(r.state.identity)
            assert model in notice and firmware in notice and "watch" in notice
            assert notice in first.structured_content["notes"]
            assert notice in (await r.tool("load_status")).structured_content["notices"]
            assert (
                notice
                in (await r.tool("bench_status")).structured_content["units"][0][
                    "notices"
                ]
            )


@pytest.mark.anyio
async def test_a_load_that_holds_says_so_after_each_reading_and_in_a_grant(
    tmp_path, monkeypatch
):
    """The OWON plays one: it says that it's at its amps, and stays on."""
    read = OwonOELFamily.read_measurements

    def holding(driver, ctx):
        return replace(read(driver, ctx), holding=("amps",))

    monkeypatch.setattr(OwonOELFamily, "holds", frozenset({"amps", "watts"}))
    monkeypatch.setattr(OwonOELFamily, "read_measurements", holding)
    async with load_rig(ADAPTER, tmp_path) as r:
        says = "The load is at its own 0.11 A setting. It holds there, and goes on drawing."
        off = (await r.tool("load_status")).structured_content
        assert not any("holds there" in note for note in off["notes"])
        assert says in (await r.input_on())["notes"]
        for name, asked in (("status", {}), ("configure", {"setpoint": 0.05})):
            result = (await r.tool(f"load_{name}", **asked)).structured_content
            assert says in result["notes"] and result["input"] == "on", name
        r.tap.answers["CURR:PROT?"] = [b"ERR\n"]  # so not the setting from before
        notes = (await r.tool("load_status")).structured_content["notes"]
        assert says.replace("0.11 A", "current") in notes, notes
        r.tap.answers["MEAS:ALL:INFO?"] = [b"8.000,0.110,0.880,ON,OFF,OFF\n"]
        tripped = (await r.tool("load_status")).structured_content
        assert tripped["input"] == "on" and tripped["trip_flags"]["ovp"]
        assert not any("holds there" in note for note in tripped["notes"])
        [line] = [
            n
            for n in r.driver.grant_notes({"INPUT": ChannelLimit(volts=5, amps=1)})
            if "shut off:" in n
        ]
        assert "load: at its amps or watts setting it doesn't shut off" in line


@pytest.mark.anyio
async def test_a_strange_inp_reply_is_unknown(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as r:
        for bad in (b"OFF \n", b"1\n", b"off\n", b"\n"):
            r.tap.answers["INP?"] = [bad]
            status = await r.tool("load_status")
            assert not status.is_error, text(status)
            assert status.structured_content["input"] == r.live == "unknown"
            assert r.worker.takeovers() == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity, live",
    [(None, "off"), (b"OWON,OEL1520,1234567,FV:V1.5.0\nOFF\n", "unknown")],
    ids=["before the identity", "after it too"],
)
async def test_only_a_line_from_after_the_identity_casts_doubt(
    tmp_path, identity, live
):
    async with load_rig(ADAPTER, tmp_path) as r:
        ADAPTER.switch_off(r.sim)
        with pytest.raises(TransportError):
            await r.read()
        # The next call opens the port while the load is still starting.
        ADAPTER.switch_on(r.sim)
        r.tap.answers["*IDN?"] = [identity]
        status = (await r.tool("load_status")).structured_content
        assert "The load sent 'z' unasked." in status["notes"]
        assert status["input"] == r.live == live


@pytest.mark.anyio
async def test_a_restart_seen_on_a_failed_connection_is_no_takeover(tmp_path):
    """The one before it had gone silent, and the next one has nothing to show. It
    explains that one alone."""
    async with load_rig(ADAPTER, tmp_path) as r:
        await r.hold()
        await r.unplug()
        r.tap.after["*IDN?"] = ADAPTER.restart
        with pytest.raises(TransportError):
            await r.read()
        await r.write()
        assert r.worker.takeovers() == 0 and r.sim.remote
        ADAPTER.take_panel(r.sim)
        await r.unplug()
        with pytest.raises(ToolError, match="bench_reclaim"):
            await r.write()
        assert r.worker.takeovers() == 1


@pytest.mark.anyio
async def test_fault_codes_become_notes(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as r:
        for code, meaning in (
            (2, "high voltage (code 2)"),
            (8, "high current (code 8)"),
            (16, "high power (code 16)"),
            (4, "code 4"),
        ):
            r.tap.say(f"CH1 Output_Fault_Code {code}".encode())
            status = await r.tool("load_status")
            assert not status.is_error, text(status)
            assert any(meaning in n for n in status.structured_content["notes"])
            assert not any(
                "reported high" in n for n in status.structured_content["notices"]
            )
        r.tap.answers["MEAS:ALL:INFO?"] = [
            b"CH1 Output_Fault_Code 84.991,0.000,0.000,OFF,OFF,OFF\n",
            None,
        ]
        r.mark()
        status = (await r.tool("load_status")).structured_content
        assert r.sent.count("MEAS:ALL:INFO?") == 2
        assert not any("code 8" in n for n in status["notes"])
        assert status["readings"]["volts"] == 0
        # The sampled flags come from the same reply as the three readings.
        await r.hold()
        r.tap.answers["MEAS:ALL:INFO?"] = [b"5.000,0.100,0.500,ON,OFF,?\n"]
        r.mark()

        def sample_now(ctx):
            with r.driver._sequence(ctx, "read"):
                return r.driver.read_measurements(ctx)

        sample = await r.submit(sample_now, writes=False)
        assert (sample.volts, sample.amps, sample.watts) == (5, 0.1, 0.5)
        assert sample.trip_flags == {"ovp": True, "ocp": False, "opp": None}
        assert r.sent == ["INP?", "MEAS:ALL:INFO?"]


@pytest.mark.anyio
async def test_an_oel85_is_identified_told_it_is_not_supported_yet_and_its_reads_are_refused(
    tmp_path,
):
    async with load_rig(ADAPTER, tmp_path) as r:
        r.tap.answers[ADAPTER.measure] = [ADAPTER.trip_reply]
        before = (await r.tool("load_status")).structured_content
        assert any("OCP" in n for n in before["notices"])
        assert any("shutoff last read" in n for n in before["notices"])
        r.tap.answers.clear()
        await r.unplug()
        ADAPTER.other_model(r.sim)
        r.mark()
        status = await r.tool("load_status")
        assert not status.is_error, text(status)
        data = status.structured_content
        assert data["model"] == "OEL8512" and data["input"] == "unknown"
        assert not any("OCP" in n or "shutoff" in n for n in data["notices"])
        assert "verified" in data["input_reason"]
        assert any(
            "OEL85" in n and "not supported yet" in n and "bench report" in n
            for n in r.state.notices
        )
        for command in ("INP?", "FUNC?", "INP:SHOR?", "MODE?"):
            result = await r.tool("command_query", instrument="load", command=command)
            assert result.is_error and "verified" in text(result)
        result = await r.tool("load_configure", mode="cc")
        assert result.is_error and "not supported yet" in text(result)
        with pytest.raises(ToolError, match="not supported yet"):
            await r.write()
        assert r.sent == ["*IDN?"]
        stopped = await r.tool("load_input_off")
        assert stopped.structured_content["outputs"] == {"INPUT": "unknown"}
        assert "INP 0" in r.sent and "INP?" not in r.sent

        # The worker accepts a direct identity too. Use its row for limits,
        # panel advice and support, even without a new transport.
        r.sim.model = "OEL1515"
        identified = await r.tool("command_query", instrument="load", command="*IDN?")
        assert not identified.is_error, text(identified)
        assert r.driver.row == r.state.identity.row
        data = (await r.tool("load_status")).structured_content
        assert data["input"] == "off" and "150 W" in data["limits"]


@pytest.mark.anyio
async def test_func_dyn_and_mode_are_refused_on_every_route(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as r:
        r.mark()
        for tool in ("command_set", "command_live", "command_query"):
            for command in ("FUNC DYN", "MODE", "MODE 2", "INP 1", "VOLT:PROT 10"):
                refused = await r.tool(tool, instrument="load", command=command)
                assert refused.is_error and "wasn't sent" in text(refused)
            for command in ("CURR:PROT 0", "VOLT:PROT 0.0", "POW:PROT -0"):
                refused = await r.tool(tool, instrument="load", command=command)
                assert refused.is_error and "no protection" in text(refused), text(
                    refused
                )
        assert (await r.tool("load_configure", mode="dyn")).is_error
        for entry, args, reason in (
            ("function", {"mode": "DYN"}, "dynamic"),
            ("mode", {}, "test program"),
            ("current.protection", {"amps": 0}, "no protection"),
            ("voltage.protection", {"volts": 0}, "no protection"),
            ("power.protection", {"watts": 0}, "no protection"),
            ("power.protection", {"watts": 0.0000001}, "no protection"),
            ("current.protection", {"amps": 2}, "shutoff settings"),
            ("input", {"state": 1}, "input_on"),
        ):

            def send(ctx, entry=entry, args=args):
                ctx.send(entry, args)

            with pytest.raises(ToolError, match=reason):
                await r.submit(send, writes=True)
        assert r.sent == []
        await r.hold()
        r.mark()
        normal = await r.tool("command_query", instrument="load", command="MODE?")
        assert not normal.is_error and normal.structured_content["reply"] == "0"
        assert r.sent == ["INP?", "MODE?"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "send, wire",
    [
        (lambda load, ctx: load.set_setpoint(ctx, "cc", 1e-3), "CURR 0.001"),
        (lambda load, ctx: load.set_setpoint(ctx, "cr", 7500.0), "RES 7500"),
        (lambda load, ctx: load.set_level(ctx, "volts", 150.0), "VOLT:PROT 150"),
        (lambda load, ctx: load.set_level(ctx, "amps", 1e-3), "CURR:PROT 0.001"),
        (lambda load, ctx: load.set_level(ctx, "watts", 299.999), "POW:PROT 299.999"),
    ],
)
async def test_levels_and_setpoints_go_out_as_plain_decimals(
    tmp_path, monkeypatch, send, wire
):
    async with load_rig(ADAPTER, tmp_path) as r:
        # What an approved turn-on sets while it sends the levels.
        monkeypatch.setattr(r.driver, "energizing", "levels")

        def sequence(ctx):
            with r.driver._sequence(ctx, "change"):
                send(r.driver, ctx)

        await r.submit(sequence, writes=True)
        assert wire in r.sent


def test_the_load_is_found_by_its_usb_port(monkeypatch, tmp_path):
    """Its USB port reports no serial number, so nothing else tells it from another."""
    path = tmp_path / "bench.toml"
    path.write_text(f'state_dir = "{tmp_path}"\n{LOAD}')
    unit = load_bench_bytes(path)[0].units["load"]
    node = DeviceNode(Path("/dev/ttyUSB3"), "1-2", "1a86", "7523", "")
    looked = []
    monkeypatch.setattr(
        discovery, "find_serial", lambda *ids, **by: looked.append((ids, by)) or node
    )
    link = OwonOELFamily.open_transport(unit)
    assert isinstance(link, OwonOELTransport)
    assert (link.node, link.usb_path) == ("/dev/ttyUSB3", "1-2")
    assert looked == [(("1a86", "7523", unit.usb_serial), {"usb_port": "1-2"})]
