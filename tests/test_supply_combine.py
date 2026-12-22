from beamfind.instruments.keithley2230 import LAYOUT_2230
from beamfind.supply.combine import members_of, output_for, refusal, usable_outputs
from beamfind.supply.high_voltage import crosses, high_voltage_text


def test_usable_outputs_by_mode():
    assert usable_outputs(LAYOUT_2230, "NONE") == ("CH1", "CH2", "CH3")
    assert usable_outputs(LAYOUT_2230, "SERIES") == ("V1+V2", "CH3")
    assert usable_outputs(LAYOUT_2230, "PARALLEL") == ("I1+I2", "CH3")
    assert usable_outputs(LAYOUT_2230, "TRACK") == ()
    assert usable_outputs(LAYOUT_2230, None) == ()


def test_refusals_name_the_way_on():
    assert 'combine="series"' in refusal("V1+V2", LAYOUT_2230, "NONE", "supply")
    assert "use CH1" in refusal("CH2", LAYOUT_2230, "SERIES", "supply")
    assert refusal("CH1", LAYOUT_2230, "SERIES", "supply") is None
    assert refusal("CH3", LAYOUT_2230, "SERIES", "supply") is None


def test_ch1_maps_to_the_combined_output():
    assert output_for(LAYOUT_2230, "CH1", "SERIES") == "V1+V2"
    assert output_for(LAYOUT_2230, "CH1", "PARALLEL") == "I1+I2"
    assert output_for(LAYOUT_2230, "CH1", "NONE") == "CH1"
    assert output_for(LAYOUT_2230, "CH3", "SERIES") == "CH3"


def test_members_of():
    assert members_of(LAYOUT_2230, "I1+I2") == ("CH1", "CH2")
    assert members_of(LAYOUT_2230, "CH3") == ("CH3",)


def test_high_voltage_text():
    pair = ("CH1 (V1+V2, series)", 45.0, 30.0)
    clause = "CH1 (V1+V2, series): 45 V, above your 30 V high-voltage line"
    assert high_voltage_text([pair]) == clause
    assert high_voltage_text([pair, ("CH3", 4.5, 3.0)]) == (
        clause + "; CH3: 4.5 V, above your 3 V high-voltage line"
    )
    assert high_voltage_text([]) is None
    assert crosses(30.0, 30.0) is False
