"""Configure a serial instrument whose cable has no USB serial number."""

import pytest

from beamfind import daemon
from beamfind.config import ConfigError, load_bench
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.transports.serial import LineFraming
from tests.instruments.test_base import SERIAL_UNIT, SerialMeter
from tests.test_app_swap import write_bench

PORT = "1-6.6"


class PortMeter(SerialMeter):
    """A serial driver that can use a port."""

    allow_usb_port = True
    line_framing = LineFraming(clear_byte=None)


def test_a_blank_usb_serial_is_still_refused_without_usb_port(unit_config):
    for blank in ("", " "):
        with pytest.raises(ConfigError, match="usb_serial.*usb_port"):
            PortMeter(unit_config(**{**SERIAL_UNIT, "usb_serial": blank}))
        with pytest.raises(ConfigError, match="usb_serial"):
            Keithley2230(unit_config(usb_serial=blank))
    meter = PortMeter(unit_config(**{**SERIAL_UNIT, "usb_serial": "1234567"}))
    assert meter.unit.usb_serial == "1234567" and meter.unit.usb_port is None


def test_usb_port_is_refused_for_a_driver_that_did_not_opt_in(tmp_path):
    for driver in (
        "fluke45",
        "dmm4020",
        "fluke8808a",
        "keithley2230",
        "tek_mso2000",
        "tek_afg",
    ):
        entry = (
            f'[units.device]\ndriver = "{driver}"\n'
            'instrument_serial = "1234567"\nwiring_date = 2026-12-21\n'
        )
        with pytest.raises(
            ConfigError, match=r"units\.device\.usb_serial: Field required"
        ):
            load_bench(write_bench(tmp_path, entry))
        for serial in ("", 'usb_serial = "1234567"\n'):
            path = write_bench(tmp_path, entry + serial + f'usb_port = "{PORT}"\n')
            with pytest.raises(
                ConfigError, match=rf"{driver}.*usb_serial.*usb_port"
            ) as refused:
                daemon.check_bench(path, drivers_dir=None)
            if not serial:
                assert "units.device.usb_serial: Field required" in str(refused.value)
    with pytest.raises(ConfigError) as missing:
        load_bench(write_bench(tmp_path, '[units.device]\ndriver = "fluke45"\n'))
    for field in ("usb_serial", "instrument_serial", "wiring_date"):
        assert f"units.device.{field}: Field required" in str(missing.value)
    for invalid in ("", "../1-6.6", "1-6.6:1.0", "ttyUSB0", "1-6..6"):
        path = write_bench(
            tmp_path,
            f'[units.device]\ndriver = "serialmeter"\nusb_port = "{invalid}"\n',
        )
        with pytest.raises(ConfigError, match=r"units\.device\.usb_port: .*pattern"):
            load_bench(path)


def test_both_keys_together_are_refused(unit_config):
    for serial in ("1234567", "", " "):
        config = unit_config(**{**SERIAL_UNIT, "usb_serial": serial, "usb_port": PORT})
        with pytest.raises(ConfigError, match="usb_serial.*usb_port"):
            PortMeter(config)
