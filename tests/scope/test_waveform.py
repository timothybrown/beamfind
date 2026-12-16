"""The calibrated waveform every scope family's record becomes (``to_waveform``).

Each family's preamble reduces to one linear map per sample: on the Tek,
volts = (code − YOFf) × YMUlt + YZEro (Prog 2-360) and t = XZEro + n × XINcr, its
PT_Off being 0 (Prog 2-358). ``valid`` marks the samples that mean nothing as a
reading: those at the ADC's rail codes (clipped) and a family's sentinel codes."""

import dataclasses
import subprocess
import sys

import numpy as np
import pytest

from beamfind.scope.waveform import Waveform, signed_rails, validity


def make(codes, **overrides) -> Waveform:
    codes = np.asarray(codes)
    fields = {
        "channel": "CH1",
        "codes": codes,
        "t0": -1e-3,
        "dt": 2e-6,
        "y_mult": 0.01,
        "y_off": -28.0,
        "y_zero": 0.5,
        "valid": np.ones(codes.shape, dtype=bool),
        "provenance": {"unit": "scope"},
    } | overrides
    return Waveform(**fields)


def test_waveform_volts_and_validity():
    # Rail codes −128 and 127 (clipped), and -127, a sentinel code for this test.
    codes = np.array([-128, -100, -28, 0, 50, 127, -127], dtype=np.int8)
    valid = validity(codes, rails=signed_rails(1), sentinel_codes={-127})
    assert valid.dtype == np.bool_
    assert valid.tolist() == [False, True, True, True, True, False, False]
    wave = make(codes, valid=valid)
    expected = [(code - -28.0) * 0.01 + 0.5 for code in codes.tolist()]
    assert wave.volts().tolist() == pytest.approx(expected)
    assert wave.volts().dtype == np.float64
    # The code at y_off reads y_zero.
    assert wave.volts()[2] == pytest.approx(0.5)
    assert wave.times().tolist() == pytest.approx(
        [-1e-3 + n * 2e-6 for n in range(len(codes))]
    )
    assert wave.valid.tolist() == valid.tolist()
    assert wave.provenance == {"unit": "scope"}


def test_two_byte_codes_use_their_own_rails():
    assert signed_rails(1) == (-128, 127)
    assert signed_rails(2) == (-32768, 32767)
    codes = np.array([-32768, -256, 0, 32512, 32767], dtype=np.int16)
    valid = validity(codes, rails=signed_rails(2))
    assert valid.tolist() == [False, True, True, True, False]
    wave = make(codes, valid=valid, y_off=0.0, y_mult=1e-4, y_zero=0.0)
    assert wave.volts().tolist() == pytest.approx([c * 1e-4 for c in codes.tolist()])
    # A family whose ADC codes sit inside the type, such as an unsigned 8-bit code
    # held in 16 bits, names its own rails.
    unsigned = np.array([0, 1, 127, 254, 255], dtype=np.int16)
    assert validity(unsigned, rails=(0, 255)).tolist() == [
        False,
        True,
        True,
        True,
        False,
    ]
    with pytest.raises(ValueError):
        signed_rails(3)
    with pytest.raises(ValueError):
        validity(unsigned, rails=(255, 0))


@pytest.mark.parametrize("order", [">", "<"])
def test_a_waveform_takes_int16_codes_in_either_byte_order(order):
    """The Tek sends two-byte codes most significant byte first (RIBinary, its
    catalog's data.encoding, Prog 2-127), so the codes may come in the wire's byte
    order. The waveform keeps them in the machine's own."""
    codes = np.array([-32768, -256, 32512, 32767], dtype=f"{order}i2")
    wave = make(
        codes,
        valid=validity(codes, rails=signed_rails(2)),
        y_mult=1e-4,
        y_off=0.0,
        y_zero=0.0,
    )
    assert wave.volts().tolist() == pytest.approx([-3.2768, -0.0256, 3.2512, 3.2767])
    assert wave.valid.tolist() == [False, True, True, False]
    assert wave.codes.tolist() == [-32768, -256, 32512, 32767]
    assert wave.codes.dtype == np.dtype(np.int16)  # native order


def test_a_waveform_owns_read_only_copies_of_its_arrays():
    codes = np.array([1, 2, 3], dtype=np.int8)
    valid = np.array([True, True, True])
    provenance = {"unit": "scope"}
    wave = make(codes, valid=valid, provenance=provenance)
    codes[0] = 99
    valid[0] = False
    provenance["unit"] = "changed"
    assert wave.codes.tolist() == [1, 2, 3]
    assert wave.valid.tolist() == [True, True, True]
    assert wave.provenance == {"unit": "scope"}
    with pytest.raises(ValueError):
        wave.codes[0] = 5
    with pytest.raises(ValueError):
        wave.valid[0] = False
    with pytest.raises(dataclasses.FrozenInstanceError):
        wave.dt = 1.0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"codes": np.array([1.0, 2.0])}, "codes"),
        ({"codes": np.array([1, 2], dtype=np.int32)}, "codes"),
        ({"codes": np.array([1, 2], dtype=np.uint8)}, "codes"),
        ({"codes": np.array([1, 2], dtype=">u2")}, "codes"),
        ({"codes": np.array([[1, 2]], dtype=np.int8)}, "codes"),
        ({"codes": [1, 2]}, "codes"),
        ({"valid": np.array([1, 1], dtype=np.int8)}, "valid"),
        ({"valid": np.array([True])}, "valid"),
        ({"dt": 0.0}, "dt"),
        ({"dt": float("nan")}, "dt"),
        ({"t0": float("inf")}, "t0"),
        ({"y_mult": float("nan")}, "y_mult"),
        ({"y_off": "0"}, "y_off"),
        ({"y_zero": True}, "y_zero"),
        ({"channel": ""}, "channel"),
        ({"provenance": None}, "provenance"),
    ],
)
def test_a_waveform_refuses_parts_that_dont_fit(change, field):
    codes = np.array([1, 2], dtype=np.int8)
    fields = {
        "channel": "CH1",
        "codes": codes,
        "t0": 0.0,
        "dt": 1e-6,
        "y_mult": 0.01,
        "y_off": 0.0,
        "y_zero": 0.0,
        "valid": np.array([True, True]),
        "provenance": {},
    } | change
    with pytest.raises((TypeError, ValueError), match=field):
        Waveform(**fields)


def test_numpy_is_imported_lazily():
    """Importing the scope layer doesn't import numpy: only a waveform's methods
    do, so the service starts without paying for it."""
    code = (
        "import sys\n"
        "import beamfind.scope.driver, beamfind.scope.types, beamfind.scope.waveform\n"
        "import beamfind.numbers, beamfind.app\n"
        "print('numpy' in sys.modules)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"


def test_validity_only_inside_saved_rails():
    codes = np.array([-101, -100, -99, 0, 99, 100, 101], dtype=np.int16)
    assert validity(codes, rails=(-100, 100), sentinel_codes={0}).tolist() == [
        False,
        False,
        True,
        False,
        True,
        False,
        False,
    ]
