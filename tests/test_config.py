import json
import re
from datetime import date
from pathlib import Path

import pytest

from beamfind.config import BenchConfig, ConfigError, UnitConfig, load_bench
from beamfind.daemon import check_bench
from beamfind.instruments.keithley2230 import Keithley2230

UNDATED = """\
[units.supply]
driver = "keithley2230"
usb_serial = "1234567"
instrument_serial = "1234567"
"""
SUPPLY = f"{UNDATED}wiring_date = 2026-12-09\n"
# An instrument on a serial cable: the cable's USB IDs and serial, and the line
# settings, as the meter's panel sets them.
METER = """\
[units.meter]
driver = "dmm4020"
usb_vid = "0403"
usb_pid = "6015"
usb_serial = "A1B2C3D4"
instrument_serial = "1234567"
baud = 300
data_bits = 7
parity = "even"
stop_bits = 2
flow_control = "xonxoff"
current_jack = "mA"
wiring_date = 2026-12-13
wiring = { volts = "unused", current = "unused", connector = "RS-232" }
"""


def write_bench(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "bench.toml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("text", "field"),
    [
        (SUPPLY.replace("units.supply", "units.bench"), "units.bench.name"),
        (SUPPLY.replace("units.supply", "units.Supply"), "units.Supply.name"),
        (SUPPLY.replace("units.supply", f"units.{'a' * 17}"), f"units.{'a' * 17}.name"),
        (f'{SUPPLY}name = "other"\n', "units.supply.name"),
        # A misspelt key: a misspelt limits table would mean no limits.
        (f'statedir = "/tmp"\n{SUPPLY}', "statedir"),
        (
            f"{SUPPLY}[units.supply.limit]\nCH1 = {{ volts = 1 }}\n",
            "units.supply.limit",
        ),
        (f'{SUPPLY}combine_allowed = "none"\n', "units.supply.combine_allowed"),
        # Missing.
        (UNDATED, "units.supply.wiring_date"),
        (SUPPLY.replace('usb_serial = "1234567"\n', "", 1), "units.supply.usb_serial"),
        # A number is never true, in quotes or out of its range.
        (f"{SUPPLY}timer_default_s = true\n", "units.supply.timer_default_s"),
        (f'{SUPPLY}timer_default_s = "3600"\n', "units.supply.timer_default_s"),
        (f"{SUPPLY}timer_default_s = 0\n", "units.supply.timer_default_s"),
        (f"{SUPPLY}timer_default_s = 60001\n", "units.supply.timer_default_s"),
        # A path that depends on where the service runs, or on an unknown user.
        (f'socket_path = "relative/place"\n{SUPPLY}', "socket_path"),
        (f'state_dir = "~nosuchuserxyz/state"\n{SUPPLY}', "state_dir"),
        # A serial that can't be one field of an *IDN? reply.
        (METER.replace('"1234567"', '"1234,567"'), "units.meter.instrument_serial"),
        (METER.replace('"1234567"', '""'), "units.meter.instrument_serial"),
        (METER.replace('"0403"', '"0403A"'), "units.meter.usb_vid"),
        (METER.replace('serial = "A1B2C3D4"', 'port = "../1"'), "units.meter.usb_port"),
        (METER.replace("300", "9601"), "units.meter.baud"),
        (METER.replace("stop_bits = 2", "stop_bits = true"), "units.meter.stop_bits"),
        (METER.replace('"even"', '"mark"'), "units.meter.parity"),
        (METER.replace('"xonxoff"', '"hardware"'), "units.meter.flow_control"),
        (METER.replace('"mA"', "10"), "units.meter.current_jack"),
    ],
)
def test_a_mistake_in_the_file_is_refused_by_name(tmp_path, text, field):
    with pytest.raises(ConfigError, match=rf"bench\.toml: {re.escape(field)}: "):
        load_bench(write_bench(tmp_path, text))


@pytest.mark.parametrize(
    ("raw", "says"),
    [
        (None, r"bench\.toml: can't read it"),
        (b"[units.supply\n", r"bench\.toml, line 1"),
        (b'[units.supply.wiring]\nCH1 = "10 \xd9"\n', r"bench\.toml, line 2: .*UTF-8"),
    ],
    ids=["missing", "not TOML", "not UTF-8"],
)
def test_a_file_that_cant_be_read_says_where(tmp_path, raw, says):
    path = tmp_path / "bench.toml"
    if raw is not None:
        path.write_bytes(raw)
    with pytest.raises(ConfigError, match=says):
        load_bench(path)


def test_a_file_using_every_kind_of_value_loads(tmp_path):
    name, serial = "a" * 16, "x" * 64  # the longest of each
    supply = (
        SUPPLY.replace("units.supply", f"units.{name}")
        .replace('usb_serial = "1234567"', 'usb_serial = "12 34,567"')
        .replace('instrument_serial = "1234567"', f'instrument_serial = "{serial}"')
    )
    bench = load_bench(
        write_bench(tmp_path, f'socket_path = "~/mcp.sock"\n{supply}{METER}')
    )
    assert bench.socket_path == Path.home() / "mcp.sock"
    assert bench.state_dir == Path.home() / ".local" / "state" / "beamfind"
    unit = bench.units[name]
    assert (unit.name, unit.driver) == (name, "keithley2230")
    assert (unit.usb_serial, unit.instrument_serial) == ("12 34,567", serial)
    assert type(unit.wiring_date) is date and unit.wiring_date == date(2026, 12, 9)
    assert unit.baud is None and unit.usb_vid is None  # only a serial cable's
    meter = bench.units["meter"]
    assert (meter.usb_vid, meter.usb_pid, meter.usb_serial) == (
        *("0403", "6015"),
        "A1B2C3D4",
    )
    line = (meter.baud, meter.data_bits, meter.parity, meter.stop_bits)
    assert line == (300, 7, "even", 2)
    assert (meter.flow_control, meter.current_jack) == ("xonxoff", "mA")


def test_values_survive_the_drivers_check(tmp_path):
    """A whole number is a limit like any other, and a meter keeps the driver name
    it was given, not its family's."""
    path = write_bench(
        tmp_path,
        f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n{SUPPLY}"
        "[units.supply.limits]\nCH1 = { volts = 12, amps = 1 }\n"
        "CH2 = { volts = 1.0, amps = 0.1 }\nCH3 = { volts = 1.0, amps = 0.1 }\n"
        '"V1+V2" = { volts = 0, amps = 0 }\n"I1+I2" = { volts = 0, amps = 0 }\n'
        + METER.replace("xonxoff", "none"),
    )
    units = check_bench(path, drivers_dir=tmp_path / "instruments").units
    policy = Keithley2230(units["supply"]).policy("CH1")
    assert (policy["volts"], policy["amps"]) == (12.0, 1.0)
    assert type(policy["volts"]) is float and type(policy["amps"]) is float
    assert units["meter"].driver == "dmm4020"


def test_units_key_must_match_unit_name(tmp_path):
    unit = UnitConfig(
        name="dmm",
        driver="keithley2230",
        usb_serial="1",
        instrument_serial="1",
        wiring_date=date(2026, 12, 9),
    )
    with pytest.raises(ValueError, match="doesn't match the instrument's name 'dmm'"):
        BenchConfig(units={"supply": unit}, state_dir=tmp_path)
