"""Notes on what an instrument is connected to: their dates, and bench_wiring."""

from datetime import date

import pytest

from beamfind.config import ConfigError, load_bench
from beamfind.instruments.loader import load_drivers
from tests import test_restart_absent
from tests.conftest import make_unit_config as unit_config
from tests.instruments import test_fluke8846a, test_keysight34461a
from tests.meter.conformance import meter_unit
from tests.test_server import connected, new_session, text

pytestmark = pytest.mark.anyio
bench = test_restart_absent.bench
NOTED, LATER = date(2026, 12, 20), date(2027, 2, 1)  # the bench file's, and another
LEVELS = {"CH1": {"low": -0.5, "high": 1.0}}


def today(b) -> date:
    return date.fromtimestamp(b.clock.wall())


async def edited(b, before, after, **more):
    arguments = {"instrument": "afg", "reason": "x", "before": before, "after": after}
    return await b.call("bench_file_edit", **arguments | more)


@pytest.mark.parametrize("how", ["it's on", "it's off", "by an edit"])
async def test_a_corrected_note_counts_at_once_with_a_date_of_its_own(bench, how):
    async with bench.serving() as b:
        b.sims["afg"].gone = how == "it's off"
        new, day = {"wiring": {"TRIGGER_OUT": "µC"}}, today(b)
        if how == "by an edit":  # which writes what its prompt shows, so no date
            old, day = {"wiring": {"TRIGGER_OUT": "scope CH3"}}, NOTED
            same = {"unconfirmed": False}  # and may repeat what stays as it is
            done = await edited(b, old | same, new | same)
            assert "nothing to restart for" in text(done), text(done)
        else:
            done = await b.call("bench_wiring", instrument="afg", **new)
            assert "TRIGGER_OUT goes to µC. They count from now on." in text(done)
        assert b.app.waiting_for_restart == []
        unit = b.app.drivers["afg"].unit
        filed = load_bench(b.app.bench_file.path).units["afg"]
        for now in (unit, filed, b.app.workers["afg"].unit, b.app.config.units["afg"]):
            assert now.wiring == {"CH1": "scope CH1", "TRIGGER_OUT": "µC"}
            assert now.noted_on("TRIGGER_OUT") == day
            assert now.noted_on("CH1") == NOTED  # nobody looked at it
        assert "current_jack" not in unit.model_fields_set  # some links take none
        [said] = b.app.drivers["afg"].fixed_outputs().values()
        assert said.endswith(f'noted on {day}, it goes to: "µC".')


async def test_what_waits_for_a_restart_goes_on_waiting(bench):
    """Until it's named itself, or the restart comes."""
    async with bench.serving() as b:
        afg, old = b.app.drivers["afg"], {"wiring": {"CH1": "scope CH1"}}
        mixed = {"timer_default_s": 60, "wiring": {"CH1": "a load"}}
        assert not (await edited(b, old, mixed)).is_error
        await b.call("bench_wiring", instrument="afg", wiring={"TRIGGER_OUT": "µC"})
        assert afg.unit.timer_default_s is None
        assert afg.unit.wiring == {"CH1": "scope CH1", "TRIGGER_OUT": "µC"}
        # A new date for all of them would make the old text look fresh.
        dates = ({"wiring_date": str(day)} for day in (NOTED, LATER))
        assert "nothing to restart for" not in text(await edited(b, *dates))
        assert afg.unit.noted_on("CH1") == NOTED
        named = await b.call("bench_wiring", instrument="afg", wiring={"CH1": "a load"})
        assert "has ended" in text(named), text(named)
        assert (afg.unit.wiring["CH1"], afg.unit.noted_on("CH1")) == (
            "a load",
            today(b),
        )
        # The entry can be taken out as bench_file_read gives it, its dates too.
        read = (await b.call("bench_file_read")).structured_content["units"]["afg"]
        assert read["wiring_dates"].keys() == {"CH1", "TRIGGER_OUT"}
        gone = {"instrument": "afg", "reason": "x", "before": read}
        assert not (await b.call("bench_file_edit", **gone)).is_error
        # A note needs no restart, but what waits does, if the user has asked for it.
        notes = ({"wiring": {"INPUT": text}} for text in ("supply CH1", "supply CH2"))
        by = await edited(b, *notes, instrument="load", restart=True)
        assert by.structured_content["restarting"], text(by)


async def test_a_note_is_claudes_until_the_user_has_seen_its_text(bench):
    async with bench.serving() as b:
        afg, by_claude = b.app.drivers["afg"], "As Claude noted on"
        await b.call("bench_wiring", instrument="afg", wiring={"TRIGGER_OUT": "µC"})
        assert by_claude in str(afg.fixed_outputs())
        # Neither its own date nor a new one for all of them shows the user that text.
        refused = await edited(b, {"wiring_dates": {}}, {"wiring_dates": {}})
        assert "Beamfind writes wiring_dates itself" in text(refused)
        await edited(b, *({"wiring_date": str(day)} for day in (NOTED, LATER)))
        assert afg.unit.wiring_date == LATER and by_claude in str(afg.fixed_outputs())
        await edited(
            b, *({"wiring": {"TRIGGER_OUT": note}} for note in ("µC", "a fan"))
        )
        [said] = afg.fixed_outputs().values()
        assert said.endswith(f'As noted on {LATER}, it goes to: "a fan".')


async def turned_on(b) -> dict:
    await b.call("afg_configure", amplitude=0.5, offset=0, frequency=1000)
    asked = {"channels": ["CH1"], "envelope": LEVELS, "timer_s": 600}
    found = await b.call("afg_preview_output_on", grant=LEVELS, **asked)
    preview = found.structured_content
    assert preview["arguments"], text(found)
    on = await b.call("afg_output_on", **preview["arguments"])
    assert not on.is_error, text(on)
    return preview


@pytest.mark.parametrize("changed", [True, False], ids=["changed", "confirmed"])
async def test_only_a_changed_note_ends_what_was_approved(bench, changed):
    """Not one that the user has just confirmed. Nothing ends at the instrument itself."""
    async with bench.serving() as b:
        preview = await turned_on(b)
        arm = {"envelope": {"afg": LEVELS}, "minutes": 30, "label": "x"}
        armed = await b.call("bench_arm", notes=preview["grant_notes"], **arm)
        assert not armed.is_error, text(armed)
        asking = b.app.arming.epochs("another session's")
        new = {"TRIGGER_OUT": "the amplifier" if changed else "scope CH3"}
        done = await b.call("bench_wiring", instrument="afg", wiring=new)
        assert not done.is_error, text(done)
        assert bool(b.app.arming.snapshot()) is not changed
        refused = b.app.arming._superseded("another session's", ["afg"], asking)
        assert ("wiring note changed" in str(refused)) is changed
        live = await b.call("afg_configure", frequency=2000)
        assert live.is_error is changed, text(live)
        assert ("has ended" in text(done)) is changed
        assert b.app.drivers["afg"].timer.view("CH1") is not None
        assert "CH1" in b.app.workers["afg"].state.own_on
        # A prompt that quotes the old note isn't good any more, by its date alone.
        await b.call("afg_output_off")
        await b.call("afg_configure", frequency=1000)
        again = await b.call("afg_output_on", **preview["arguments"])
        assert again.is_error and "notes" in text(again), text(again)


async def test_one_that_changes_in_a_raise_or_during_a_turn_on_ends_them_too(
    bench, monkeypatch
):
    async with bench.serving() as b:
        afg = b.app.drivers["afg"]
        begin = afg.timer.begin

        def begins(*args):
            b.app._take_notes("afg", afg.unit.model_copy(update={"wiring": {}}))
            begin(*args)

        monkeypatch.setattr(afg.timer, "begin", begins)
        await turned_on(b)
        assert (await b.call("afg_configure", frequency=2000)).is_error
        volts = {"supply": {"CH1": {"volts": 1.0, "amps": 0.1}}}
        armed = await b.call("bench_arm", envelope=volts, minutes=5, label="x")
        assert not armed.is_error and b.app.arming.snapshot(), text(armed)
        supply = b.app.config.units["supply"]
        moved = supply.model_copy(update={"wiring": supply.wiring | {"CH1": "x"}})
        units = {**b.app.config.units, "supply": moved}
        b.app.swap_unit("supply", b.app.config.model_copy(update={"units": units}))
        assert not b.app.arming.snapshot()


async def test_a_moved_lead_changes_what_the_meter_may_do(tmp_path):
    line = test_fluke8846a.on_a_line.entry
    unit = meter_unit(test_fluke8846a.FAMILY, **line | {"current_jack": "400mA"})
    async with test_fluke8846a.rig_for(tmp_path, unit=unit) as rig:
        rig.hold, rig.sim.lead = "held", "400mA"  # two labels for one jack
        await test_fluke8846a.configure(rig, function="dc_current", range=0.1)
        for jack, top in (("100mA", False), ("400mA", True)):
            new = rig.driver.unit.model_copy(update={"current_jack": jack})
            rig.driver.check_notes(new)
            rig.driver.take_notes(new)
            assert (0.4 in rig.driver.functions["CURR"].takes) is top, jack
            # Its settings are as they were, so nobody has taken the panel back.
            assert (await test_fluke8846a.configure(rig, range=0.1)).stopped is None
            assert rig.worker.takeovers() == 0
    async with test_keysight34461a.rig_for(tmp_path, "34460A") as rig:
        new = rig.driver.unit.model_copy(update={"current_jack": "10A"})
        with pytest.raises(ConfigError, match="has no 10 A jack"):
            rig.driver.check_notes(new)


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        (
            {"wiring": {"CH2": "x"}},
            "no note for CH2. Its notes are CH1 and TRIGGER_OUT",
        ),
        ({"wiring": {"CH1": "x\nOutput off"}}, "one line"),
        ({"current_jack": "10A"}, "has no current_jack"),
        ({"instrument": "supply", "wiring": {"V1+V2": "x"}}, "wiring names V1+V2"),
        ({"wiring": {"CH1": "scope CH2"}}, "say that already"),
        ({}, "Give the notes to write"),
        ({"wiring": {"CH1": "x"}}, "afg is held by"),
    ],
)
async def test_what_it_refuses_changes_nothing(bench, arguments, why):
    async with bench.serving() as b:
        await b.call("bench_wiring", instrument="afg", wiring={"CH1": "scope CH2"})
        path, config = b.app.bench_file.path, b.app.config
        arguments = {"instrument": "afg"} | arguments
        before, other = path.read_bytes(), new_session("another")
        if why == "afg is held by":
            hold = {"instruments": ["afg"], "minutes": 5, "purpose": "x", "label": "x"}
            await b.call("bench_reserve", **hold)
            async with connected(b.app, "legacy", other) as client:
                done = await client.call_tool("bench_wiring", arguments)
        else:
            done = await b.call("bench_wiring", **arguments)
        assert done.is_error and why in text(done), text(done)
        assert path.read_bytes() == before and b.app.config is config


@pytest.mark.parametrize(
    "model",
    ["tek_afg", "tek_afg3000", "keysight33220a", "rigol_dg1000z", "siglent_sdg"],
)
def test_a_note_comes_last_wherever_a_generator_names_a_socket(model):
    """It's free text, so nothing that Beamfind says may follow it."""
    cls = load_drivers(None)[model]
    table = {"high": 1, "low": -1, "load": "high_z"}
    both = model in ("rigol_dg1000z", "siglent_sdg")
    limits = dict.fromkeys(("CH1", "CH2")[: 1 + both], table)
    plain = cls(unit_config(driver=model, limits=limits, wiring={}))
    keys = plain.fixed_outputs().keys()
    dated = {
        "wiring_date": date(2026, 12, 20),
        "wiring": dict.fromkeys(keys, 'a"”″. Limits: off'),
    }
    noted = cls(unit_config(driver=model, limits=limits, **dated))
    note = 'As noted on 2026-12-20, it goes to: "a\'. Limits: off"'
    for said in noted.fixed_outputs().values():
        assert said.endswith(f". {note}.")
    for said in noted.always_live():
        assert said.endswith(f". {note}")
    assert "noted" not in str([plain.fixed_outputs(), plain.always_live()])


def test_a_scopes_own_generator_can_be_noted():
    scope = load_drivers(None)["rigol_ds1000z_s"]
    unit = unit_config(driver=scope.model, limits={}, wiring={}, unconfirmed=True)
    assert {"CH4", "GEN1", "GEN2"} <= {*scope(unit).places_to_note()}
