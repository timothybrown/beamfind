import json
import re
from datetime import date
from pathlib import Path

import pytest

from beamfind.config import (
    BenchConfig,
    ChannelLimit,
    ConfigError,
    UnitConfig,
    load_bench,
)
from beamfind.daemon import check_bench
from beamfind.effects import MARKED_EFFECTS, Effect, strictest
from beamfind.instruments.keithley2230 import Keithley2230

# The behavioural tests' bench file: the shipped example's supply, with a voltage
# cap asked for on every channel.
FIXTURE = Path(__file__).parent / "fixtures" / "bench.toml"

SUPPLY_FIELDS = """\
driver = "keithley2230"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-09
"""
SUPPLY = f"[units.supply]\n{SUPPLY_FIELDS}"


def write_bench(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "bench.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_strictest():
    assert (
        strictest(Effect.PASSIVE, Effect.ENERGIZE, Effect.CONFIGURE) is Effect.ENERGIZE
    )


def test_load_the_tests_bench_file():
    cfg = load_bench(FIXTURE)
    supply = cfg.units["supply"]
    assert supply.name == "supply"
    assert supply.driver == "keithley2230"
    assert supply.usb_serial == supply.instrument_serial == "1234567"
    assert supply.fixture_revision == 1
    # The tables as the file spells them: the unit's driver judges them.
    assert supply.limits == {
        "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
        "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
        "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
        "V1+V2": {"volts": 0, "amps": 0},
        "I1+I2": {"volts": 0, "amps": 0},
    }
    assert supply.wiring == {
        "CH1": "10 Ω load through the DMM's A input; DMM V across the load",
        "CH2": "scope CH2, AC coupled, no load",
        "CH3": "nothing",
    }
    assert supply.wiring_date == date(2026, 12, 9)
    assert cfg.state_dir == Path.home() / ".local" / "state" / "beamfind"
    assert cfg.socket_path is None


@pytest.mark.parametrize(
    "name",
    [
        *("bench", "command", "capture", "job", "Supply", "s"),
        *("dmm_2", "2dmm", "abcdefghijklmnopq"),  # underscore, leading digit, 17 long
    ],
)
def test_bad_unit_names_rejected(tmp_path, name):
    path = write_bench(tmp_path, f"[units.{name}]\n{SUPPLY_FIELDS}")
    with pytest.raises(
        ConfigError, match=rf"bench\.toml: units\.{re.escape(name)}\.name: "
    ):
        load_bench(path)


def test_malformed_file_names_line(tmp_path):
    p = tmp_path / "b.toml"
    p.write_text("[units.supply\n")
    with pytest.raises(ConfigError, match=r"b\.toml.*line 1"):
        load_bench(p)


def test_missing_field_named(tmp_path):
    path = write_bench(tmp_path, '[units.supply]\ndriver="keithley2230"\n')
    with pytest.raises(
        ConfigError, match=r"bench\.toml: .*units\.supply\.usb_serial: Field required"
    ):
        load_bench(path)


def test_combine_allowed_is_no_longer_a_key(tmp_path):
    path = write_bench(tmp_path, f'{SUPPLY}combine_allowed = "none"\n')
    with pytest.raises(
        ConfigError, match=r"units\.supply\.combine_allowed: Extra inputs"
    ):
        load_bench(path)


def test_combine_other_than_none_rejected(tmp_path):
    path = write_bench(tmp_path, f'{SUPPLY}combine_allowed = "series"\n')
    with pytest.raises(ConfigError, match=r"units\.supply\.combine_allowed: "):
        load_bench(path)


def test_forbidden_dominates():
    assert (
        strictest(Effect.DESTRUCTIVE, Effect.FORBIDDEN, Effect.ENERGIZE)
        is Effect.FORBIDDEN
    )


def test_strictest_of_nothing_raises():
    with pytest.raises(ValueError):
        strictest()


def test_missing_file_named(tmp_path):
    with pytest.raises(ConfigError, match=r"absent\.toml: "):
        load_bench(tmp_path / "absent.toml")


@pytest.mark.parametrize(
    ("text", "where"),
    [
        (f'statedir = "/tmp"\n{SUPPLY}', "statedir"),
        (
            f"{SUPPLY}[units.supply.limit]\nCH1 = {{ volts = 1.0, amps = 0.1 }}\n",
            "units.supply.limit",
        ),
    ],
)
def test_unknown_keys_rejected(tmp_path, text, where):
    """A misspelt key must not be ignored: a misspelt limits table would mean no
    limits. Within a channel's table the unit's driver refuses one
    (``test_limits_tables_are_judged_by_the_driver``)."""
    with pytest.raises(ConfigError, match=rf"bench\.toml: {re.escape(where)}: "):
        load_bench(write_bench(tmp_path, text))


def test_name_key_in_unit_table_rejected(tmp_path):
    path = write_bench(tmp_path, f'{SUPPLY}name = "other"\n')
    with pytest.raises(
        ConfigError, match=r"bench\.toml: units\.supply\.name: .*table key"
    ):
        load_bench(path)


def limits_text(tmp_path: Path, ch1: str) -> str:
    """A 2230's bench file, its state under ``tmp_path``, CH1's table ``ch1``."""
    return (
        f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n{SUPPLY}"
        f"[units.supply.limits]\nCH1 = {ch1}\n"
        "CH2 = { volts = 1.0, amps = 0.1 }\nCH3 = { volts = 1.0, amps = 0.1 }\n"
        '"V1+V2" = { volts = 0, amps = 0 }\n"I1+I2" = { volts = 0, amps = 0 }\n'
    )


@pytest.mark.parametrize(
    ("ch1", "field"),
    [
        ("{ volts = -1.0, amps = 0.1 }", "volts"),
        ("{ volts = nan, amps = 0.1 }", "volts"),
        ("{ volts = 1.0, amps = inf }", "amps"),
        ("{ volts = true, amps = 0.1 }", "volts"),
        ('{ volts = 1.0, amps = "0.5" }', "amps"),
        ("{ volts = 1.0, amps = 0.1, ohms = 10 }", "ohms"),
    ],
)
def test_limits_tables_are_judged_by_the_driver(tmp_path, ch1, field):
    """The bench file keeps each limits table as it is spelt; what --check runs
    (``check_bench``) refuses a bad one through the unit's driver, naming the
    field: limits finite and not negative, a number or "none" (never true or a
    number in quotes), and no misspelt key, which would mean no limit."""
    path = write_bench(tmp_path, limits_text(tmp_path, ch1))
    assert load_bench(path).units["supply"].limits["CH1"]  # the file itself loads
    with pytest.raises(
        ConfigError, match=rf"bench\.toml: units\.supply\.limits\.CH1\.{field}: "
    ):
        check_bench(path, drivers_dir=tmp_path / "instruments")


@pytest.mark.parametrize("seconds", [0, 60001])
def test_timer_default_within_output_timer_range(tmp_path, seconds):
    path = write_bench(tmp_path, f"{SUPPLY}timer_default_s = {seconds}\n")
    with pytest.raises(ConfigError, match=r"units\.supply\.timer_default_s: "):
        load_bench(path)


def test_paths_expand_home(tmp_path):
    path = write_bench(
        tmp_path,
        f'state_dir = "~/state"\nsocket_path = "~/mcp.sock"\n{SUPPLY}',
    )
    cfg = load_bench(path)
    assert cfg.state_dir == Path.home() / "state"
    assert cfg.socket_path == Path.home() / "mcp.sock"


def test_non_utf8_file_names_line(tmp_path):
    path = tmp_path / "bench.toml"
    path.write_bytes(b'[units.supply.wiring]\nCH1 = "10 \xd9 load"\n')  # not UTF-8
    with pytest.raises(ConfigError, match=r"bench\.toml, line 2: .*UTF-8"):
        load_bench(path)


@pytest.mark.parametrize("name", ["dmm2", "abcdefghijklmnop"])  # 16 long
def test_good_unit_names_accepted(tmp_path, name):
    cfg = load_bench(write_bench(tmp_path, f"[units.{name}]\n{SUPPLY_FIELDS}"))
    assert cfg.units[name].name == name


def test_marked_effects():
    assert MARKED_EFFECTS == frozenset({Effect.ENERGIZE, Effect.DESTRUCTIVE})


def test_unresolvable_home_rejected(tmp_path):
    path = write_bench(tmp_path, f'state_dir = "~nosuchuserxyz/state"\n{SUPPLY}')
    with pytest.raises(ConfigError, match=r"bench\.toml: state_dir: .*nosuchuserxyz"):
        load_bench(path)


@pytest.mark.parametrize("field", ["state_dir", "socket_path"])
def test_relative_paths_rejected(tmp_path, field):
    path = write_bench(tmp_path, f'{field} = "relative/place"\n{SUPPLY}')
    with pytest.raises(ConfigError, match=rf"bench\.toml: {field}: .*absolute"):
        load_bench(path)


@pytest.mark.parametrize(
    ("text", "where"),
    [
        (f'{SUPPLY}timer_default_s = "3600"\n', "units.supply.timer_default_s"),
        (f"{SUPPLY}timer_default_s = true\n", "units.supply.timer_default_s"),
        (f'{SUPPLY}fixture_revision = "1"\n', "units.supply.fixture_revision"),
        (f"{SUPPLY}fixture_revision = true\n", "units.supply.fixture_revision"),
    ],
)
def test_numbers_refuse_booleans_and_strings(tmp_path, text, where):
    with pytest.raises(ConfigError, match=rf"bench\.toml: {re.escape(where)}: "):
        load_bench(write_bench(tmp_path, text))


def test_integer_limits_accepted_as_floats(tmp_path):
    path = write_bench(tmp_path, limits_text(tmp_path, "{ volts = 12, amps = 1 }"))
    unit = check_bench(path, drivers_dir=tmp_path / "instruments").units["supply"]
    policy = Keithley2230(unit).policy("CH1")
    assert policy == {
        "volts": 12.0,
        "amps": 1.0,
        "high_voltage_v": 30,
        "supply_volts_cap": False,
    }
    assert type(policy["volts"]) is float and type(policy["amps"]) is float
    limit = Keithley2230(unit).ceilings("CH1")
    assert limit == ChannelLimit(volts=12.0, amps=1.0)


def test_units_key_must_match_unit_name(tmp_path):
    unit = UnitConfig(
        name="dmm",
        driver="keithley2230",
        usb_serial="1",
        instrument_serial="1",
        wiring_date=date(2026, 12, 9),
    )
    with pytest.raises(
        ValueError,
        match=r"key 'supply' under \[units\] doesn't match the instrument's name 'dmm'",
    ):
        BenchConfig(units={"supply": unit}, state_dir=tmp_path)


def test_wiring_date_required(tmp_path):
    # Design 6: declared wiring is dated, so a unit without its date is refused.
    fields = SUPPLY_FIELDS.replace("wiring_date = 2026-12-09\n", "")
    path = write_bench(tmp_path, f"[units.supply]\n{fields}")
    with pytest.raises(
        ConfigError, match=r"bench\.toml: units\.supply\.wiring_date: Field required"
    ):
        load_bench(path)


def test_wiring_date_loads_as_date(tmp_path):
    # TOML's date literal loads as a datetime.date.
    unit = load_bench(write_bench(tmp_path, SUPPLY)).units["supply"]
    assert type(unit.wiring_date) is date
    assert unit.wiring_date == date(2026, 12, 9)


# A simulated unit answers *IDN? with instrument_serial, and identity compares the
# reply's third field with it: it must be one field the instrument could send.
@pytest.mark.parametrize(
    "serial",
    [
        *("", " ", "1234567 ", "123 4567", "1234567\n", "12\t34567"),
        *("1234,567", "1234567\u00e9", "\u2460\u2461", "1234567\x7f"),
        # Longer than any instrument's serial, and long enough to push a simulated
        # *IDN? reply past a reply's limit.
        "x" * 65,
    ],
)
def test_instrument_serial_is_one_idn_field(tmp_path, serial):
    text = SUPPLY.replace(
        'instrument_serial = "1234567"', f"instrument_serial = {json.dumps(serial)}"
    )
    with pytest.raises(
        ConfigError, match=r"bench\.toml: units\.supply\.instrument_serial: "
    ):
        load_bench(write_bench(tmp_path, text))


@pytest.mark.parametrize("serial", ["1234567", "C000101", "SN-01/2#A", "x", "x" * 64])
def test_instrument_serial_accepts_printable_ascii(tmp_path, serial):
    text = SUPPLY.replace(
        'instrument_serial = "1234567"', f'instrument_serial = "{serial}"'
    )
    unit = load_bench(write_bench(tmp_path, text)).units["supply"]
    assert unit.instrument_serial == serial


def test_usb_serial_is_not_checked(tmp_path):
    text = SUPPLY.replace('usb_serial = "1234567"', 'usb_serial = "12 34,567"')
    unit = load_bench(write_bench(tmp_path, text)).units["supply"]
    assert unit.usb_serial == "12 34,567"


# A serial unit: the cable's USB IDs and serial, and the line settings, as the meter's
# panel sets them. The file alone is checked here; the unit's driver says which of
# these it needs (tests/instruments/test_base.py).
METER_FIELDS = {
    "usb_vid": '"0403"',
    "usb_pid": '"6001"',
    "baud": "9600",
    "data_bits": "8",
    "parity": '"none"',
    "stop_bits": "1",
    "flow_control": '"none"',
    "current_jack": '"10A"',
}


def meter_text(**fields: str | None) -> str:
    """A serial unit's table, with ``fields`` replacing its values (None: left out)."""
    values = METER_FIELDS | fields
    lines = [f"{name} = {value}" for name, value in values.items() if value is not None]
    return (
        '[units.meter]\ndriver = "serialmeter"\nusb_serial = "A1B2C3D4"\n'
        'instrument_serial = "1234567"\nwiring_date = 2026-12-13\n'
        + "\n".join(lines)
        + "\n"
    )


@pytest.mark.parametrize("driver", ["fluke45", "dmm4020", "fluke8808a"])
def test_meter_driver_name_survives_the_bench_check(tmp_path, driver):
    state = f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n"
    meter = meter_text().replace("serialmeter", driver)
    wiring = 'wiring = { volts = "unused", current = "unused", connector = "RS-232" }\n'
    path = write_bench(tmp_path, state + meter + wiring)
    config = check_bench(path, drivers_dir=tmp_path / "instruments")
    assert config.units["meter"].driver == driver


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        *(("baud", str(rate), True) for rate in (300, 1200, 9600, 19200, 115200)),
        *(("data_bits", "7", True), ("stop_bits", "2", True)),
        *(("parity", '"even"', True), ("parity", '"odd"', True)),
        *(("flow_control", f'"{flow}"', True) for flow in ("xonxoff", "rtscts")),
        ("flow_control", '"dsrdtr"', True),
        ("usb_pid", '"6015"', True),
        ("current_jack", '"mA"', True),
        ("usb_vid", '"0403 "', False),
        ("usb_vid", '"0403A"', False),
        ("usb_vid", '"04O3"', False),
        ("usb_vid", '"040"', False),
        ("usb_pid", '"6001F"', False),
        ("usb_pid", "6001", False),
        ("baud", "9601", False),
        ("baud", "230400", False),
        ("baud", "110", False),
        ("baud", '"9600"', False),
        ("baud", "9600.0", False),
        ("data_bits", "6", False),
        ("data_bits", "true", False),
        ("stop_bits", "true", False),
        ("stop_bits", "1.5", False),
        ("parity", '"None"', False),
        ("parity", '"mark"', False),
        ("flow_control", '"hardware"', False),
        ("current_jack", "10", False),
    ],
)
def test_serial_unit_fields_validate(tmp_path, field, value, accepted):
    # The state directory under tmp_path, never the real one (test hygiene).
    state = f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n"
    path = write_bench(tmp_path, state + meter_text(**{field: value}))
    if not accepted:
        with pytest.raises(ConfigError, match=rf"units\.meter\.{field}: "):
            load_bench(path)
        return
    unit = load_bench(path).units["meter"]
    assert getattr(unit, field) == json.loads(value)
    assert (unit.usb_vid, unit.usb_serial) == ("0403", "A1B2C3D4")
    # Each is optional to the file, and a unit that leaves them all out has None.
    supply = load_bench(write_bench(tmp_path, state + SUPPLY)).units["supply"]
    assert all(getattr(supply, name) is None for name in METER_FIELDS)
