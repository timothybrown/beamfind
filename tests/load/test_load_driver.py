"""The load class owns the tool surface, the limits and the sequences."""

import pathlib
from dataclasses import replace

import pytest

import beamfind.load
from beamfind.config import ConfigError
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError, check_driver, tool_effects
from beamfind.load.approval import Levels, input_on_notes
from beamfind.load.driver import LoadDriver
from beamfind.load.limits import LoadModelRow
from beamfind.transports.serial import LineFraming

ROW = LoadModelRow(
    "ACME",
    "L1",
    None,
    False,
    frozenset(),
    volts=150,
    amps=20,
    watts=300,
    profile="acme",
)
LIMITS = {"volts": 30, "amps": 2, "watts": "none"}


class ExampleFamily(LoadDriver):
    """A concrete family for checks that must work without a connection."""

    model = "example_load"
    models = (ROW,)
    vid = None
    catalog_file = "example_load.json"
    family_label = "Example"
    checked_text = None
    untested_sentence = "Watch the input."
    local_key = "Local"
    transport_kind = "serial"
    line_framing = LineFraming(line_ending=b"\n", prompts=(), clear_byte=None)
    trip_time = "a second"
    trips_at_level = frozenset({"volts", "amps"})
    cc_margin_steps = 1

    @classmethod
    def open_transport(cls, unit):
        raise AssertionError("the example load is never opened")

    def _no_io(self, *args, **kwargs):
        raise AssertionError("unexpected instrument access")

    def read_input(self, ctx):
        self._no_io()

    read_measurements = read_messages = send_off = send_on = read_input
    set_level = _no_io
    read_mode = read_levels = read_short = read_remote_sense = read_test_program = (
        read_input
    )
    read_setpoint = observe_protection = set_mode = set_setpoint = check_set = _no_io
    enter_remote = leave_remote = restarted = read_input
    read_identity = reads_input = input_state = found_local = read_input

    def panel_stop(self):
        return "Press its Off key."


@pytest.fixture
def load_unit(unit_config):
    def build(**overrides):
        return unit_config(
            **{
                "name": "load",
                "driver": ExampleFamily.model,
                "usb_vid": "1a86",
                "usb_pid": "7523",
                "baud": 115200,
                "data_bits": 8,
                "parity": "none",
                "stop_bits": 1,
                "flow_control": "none",
                "limits": {"INPUT": LIMITS},
                "wiring": {"INPUT": "supply CH1"},
            }
            | overrides
        )

    return build


def test_check_class_refuses_a_concrete_model(monkeypatch):
    assert not hasattr(LoadDriver, "model")
    check_driver(ExampleFamily)

    def replaced(self, *args, **kwargs):
        return None

    # The sequences and the refusals stay the class's, and so does the tool list.
    for name in ("begin_write", "make_safe", "recover", "input_off", "validate_unit"):
        changed = type("Changed", (ExampleFamily,), {name: replaced})
        with pytest.raises(TypeError, match=name):
            check_driver(changed)

    for name, value in (
        ("local_key", None),
        ("output_bearing", False),
        ("send_off", LoadDriver.send_off),
        ("send_off", lambda self: None),
    ):
        changed = type("Changed", (ExampleFamily,), {name: value})
        with pytest.raises(TypeError):
            check_driver(changed)

    monkeypatch.setattr(LoadDriver, "model", "concrete", raising=False)
    with pytest.raises(TypeError, match="model"):
        check_driver(ExampleFamily)


def test_tools_and_effects_are_declared_once(load_unit):
    # Each tool's effect, whether a grant can run it, and its opening sentence.
    expected = {
        "status": (
            Effect.PASSIVE,
            False,
            (
                "Read the load's input, mode, setpoint, readings, protection levels"
                " and timer."
            ),
        ),
        "configure": (
            Effect.CONFIGURE,
            False,
            "Change the load's mode or setpoint.",
        ),
        "preview_input_on": (
            Effect.PASSIVE,
            False,
            "Prepare the exact arguments for turning the load's input on.",
        ),
        "input_on": (
            Effect.ENERGIZE,
            True,
            (
                "Turn on the load's input so it draws power from the source, within"
                " limits you approve."
            ),
        ),
        "input_off": (
            Effect.CONFIGURE,
            False,
            "Turn the load's input off and check that it stopped drawing.",
        ),
        "limits_lower": (
            Effect.CONFIGURE,
            False,
            "Tighten the load's voltage, current and power limits.",
        ),
        "limits_raise": (
            Effect.ENERGIZE,
            False,
            "Loosen the load's voltage, current and power limits.",
        ),
    }
    effects = {name: effect for name, (effect, _, _) in expected.items()}
    assert tool_effects(LoadDriver) == tool_effects(ExampleFamily) == effects
    tools = {
        spec.name.removeprefix("load_"): spec
        for spec in ExampleFamily(load_unit()).tool_specs("load")
    }
    assert tools.keys() == expected.keys()
    for name, (effect, armable, sentence) in expected.items():
        spec = tools[name]
        assert spec.marked == (effect is Effect.ENERGIZE), name
        assert spec.armable == armable, name
        assert spec.description.startswith(sentence + "\n"), name
        # Taking control can interrupt whoever is at the panel, so each tool that
        # does says so. What it does to a panel is for its family to say.
        assert "interrupt someone at the panel" in " ".join(spec.description.split())

    # The class's own files hold no family's commands, replies or panel.
    for file in pathlib.Path(beamfind.load.__path__[0]).glob("*.py"):
        text = file.read_text()
        for fact in ("OWON", "OEL", "SYST:", "INP", "empty line", "home screen"):
            assert fact not in text.replace("INPUT", ""), (file.name, fact)


def test_limits_need_all_three_fields_each_a_number_or_none(load_unit):
    for missing in LIMITS:
        given = {name: value for name, value in LIMITS.items() if name != missing}
        with pytest.raises(ConfigError, match=f"{missing}: field required"):
            ExampleFamily(load_unit(limits={"INPUT": given}))
    for name in LIMITS:
        for value in (0, 0.0, -1):
            with pytest.raises(ConfigError, match=f"{name} must be above 0") as refused:
                ExampleFamily(load_unit(limits={"INPUT": LIMITS | {name: value}}))
            assert "read a protection level of 0 as no protection" in str(refused.value)
        for value in ("max", True):
            with pytest.raises(ConfigError, match=f"{name}: expected"):
                ExampleFamily(load_unit(limits={"INPUT": LIMITS | {name: value}}))
    for channels in ({}, {"CH1": LIMITS}, {"INPUT": LIMITS, "CH1": LIMITS}):
        with pytest.raises(ConfigError, match="one limits table, INPUT"):
            ExampleFamily(load_unit(limits=channels))

    # People approve this text, so it shows each number exactly, in plain digits.
    for value, shown in (
        (2.000001, "2.000001"),
        (0.1, "0.1"),
        (1e-7, "0.0000001"),
        (20.0, "20"),
        (1234567.875, "1234567.875"),
        (1e20, "100000000000000000000"),
    ):
        driver = ExampleFamily(
            load_unit(limits={"INPUT": dict.fromkeys(LIMITS, value)})
        )
        line = f"INPUT up to {shown} V, {shown} A and {shown} W"
        assert driver.limit_lines() == [line]

    # A "none" has no number until the load is identified, even beside numbers.
    driver = ExampleFamily(load_unit())
    policy = driver.policy("INPUT")
    assert driver.check_policy("INPUT", policy) is None
    assert driver.check_policy("CH1", policy)
    assert driver.limit_lines() == [
        "INPUT up to 30 V, 2 A and the model's rating in watts"
    ]
    for read in (
        lambda: driver.ceilings("INPUT"),
        lambda: driver.resolve_watts(policy),
    ):
        with pytest.raises(ToolError, match="load_status"):
            read()

    driver.row = ROW
    limit = driver.ceilings("INPUT")
    assert (limit.volts, limit.amps, driver.resolve_watts(policy)) == (30, 2, 300)
    assert driver.limit_lines() == ["INPUT up to 30 V, 2 A and 300 W (the L1's rating)"]
    unlimited = dict.fromkeys(LIMITS, "none")
    limit = driver.resolve("INPUT", unlimited)
    assert (limit.volts, limit.amps, driver.resolve_watts(unlimited)) == (150, 20, 300)


def test_opening_sentences_fit_and_never_say_unit(load_unit):
    from beamfind.instruments.loader import load_drivers
    from beamfind.server import INSTRUCTIONS_LIMIT, instructions_for

    families = set(load_drivers(None).values())
    assert len(instructions_for(families)) < INSTRUCTIONS_LIMIT
    for spec in ExampleFamily(load_unit()).tool_specs("load"):
        assert len(spec.description.splitlines()[0]) <= 100
        assert "unit" not in spec.description.lower()
    for family in families:
        if issubclass(family, LoadDriver):
            words = family.instructions_paragraph
            assert "unit" not in words.lower()
            assert "timer" in words and "its own trips" in words
            assert words.index("keep drawing") < words.index("input_off")
            assert words.index("input_off") < words.index("bench_safe")
            assert words.index("bench_safe") < words.index("latched trip")
            assert (
                words.index("latched trip")
                < words.index("input_on")
                < words.index("prompt")
            )


def test_none_limits_show_and_resolve_to_the_identified_models_rating(load_unit):
    driver = ExampleFamily(load_unit(limits={"INPUT": dict.fromkeys(LIMITS, "none")}))
    [notice] = driver.limit_notices()
    assert notice.count("the model's rating") == 3
    driver.row = ROW
    policy = driver.policy("INPUT")
    limit = driver.ceilings("INPUT")
    assert (limit.volts, limit.amps, driver.resolve_watts(policy)) == (150, 20, 300)
    assert (
        driver.limit_notices()
        == driver.limit_lines()
        == [
            "INPUT up to 150 V (the L1's rating), 20 A (the L1's rating) and 300 W (the L1's rating)"
        ]
    )


def test_limits_are_shown_on_one_line(load_unit):
    driver = ExampleFamily(load_unit())
    driver.row = ROW
    policy = {"volts": 150.001, "amps": 2, "watts": 300}
    assert driver.limit_lines(policies={"INPUT": policy}) == [
        "INPUT up to 150.001 V, 2 A and 300 W"
    ]
    [warning] = driver.limit_notices_for({"INPUT": policy})
    assert (
        "150.001 V" in warning and "150 V" in warning and "load_limits_lower" in warning
    )
    assert not driver.limit_notices_for({"INPUT": policy | {"volts": 150}})

    driver.replace_unit(load_unit(limits={"INPUT": policy | {"amps": 21}}))
    with pytest.raises(ToolError) as refused:
        driver._lower_policies({"INPUT": {"volts": 150}})
    assert (
        "A limit of 21 A is above the L1's rating of 20 A. Lower it in the same call."
        in str(refused.value)
    )
    _, after = driver._lower_policies({"INPUT": {"volts": 150, "amps": 20}})
    assert after == {"INPUT": {"volts": 150, "amps": 20, "watts": 300}}


def test_a_value_is_formatted_as_a_plain_decimal_at_the_step():
    from beamfind.load import limits

    for value, step, shown in (
        (0.1, 0.001, "0.100"),
        (10, 0.01, "10.00"),
        (1e-7, 1e-7, "0.0000001"),
    ):
        assert limits.format_value(value, step) == shown
    with pytest.raises(ValueError):
        limits.format_value(0.1234, 0.001)


def test_a_readback_within_half_a_step_matches():
    from beamfind.load import limits

    for actual in (1.0005, 1, 0.9995):
        assert limits.matches(1, actual, 0.001)
    for actual in (None, 1.000501, 0.999499):
        assert not limits.matches(1, actual, 0.001)


def test_the_change_line_shows_all_three_limits(load_unit):
    before = {"volts": 30, "amps": 1e-7, "watts": 30}
    driver = ExampleFamily(load_unit(name="sink", limits={"INPUT": before}))
    driver.row = ROW
    after = before | {"amps": 2.0000000000000004, "watts": "none"}
    assert driver._proposed_change({"INPUT": after}) == (
        "sink INPUT up to 30 V, 0.0000001 A and 30 W"
        " → up to 30 V, 2.0000000000000004 A and 300 W (the L1's rating)"
    )
    for proposal, reason in (
        ({"INPUT": before}, "raise"),
        ({"INPUT": before | {"volts": 10}}, "raise"),
        ({"INPUT": after | {"volts": 10}}, "split"),
        ({"INPUT": {"amps": 1}}, "required"),
        ({"CH1": after}, "INPUT"),
        ({"INPUT": after | {"watts": 0}}, "above 0"),
        ({"INPUT": after | {"amps": 20.000001}}, "rating"),
    ):
        with pytest.raises(ToolError, match=reason):
            driver._proposed_change(proposal)
    assert driver.policy("INPUT") == before


def test_a_lower_takes_none_to_a_number_and_a_raise_takes_it_back(load_unit):
    driver = ExampleFamily(load_unit())
    driver.row = ROW
    before, after = driver._lower_policies({"INPUT": {"watts": 30}})
    assert before == {"INPUT": LIMITS}
    assert after == {"INPUT": LIMITS | {"watts": 30}}
    driver.replace_unit(load_unit(limits=after))
    assert driver._proposed_change(before) == (
        "load INPUT up to 30 V, 2 A and 30 W"
        " → up to 30 V, 2 A and 300 W (the L1's rating)"
    )
    for field in LIMITS:
        with pytest.raises(ToolError, match="load_limits_raise"):
            driver._lower_policies({"INPUT": {field: "none"}})
    assert driver.policy("INPUT") == after["INPUT"]


FREELY = "While the input is on, this session may change the"
ONLY_TRIPS = "In this mode only the trips above limit the current."


@pytest.mark.parametrize(
    "changes, line, shown",
    [
        ({}, "The load draws 0.1 A.", True),
        ({}, f"{FREELY} current without asking, up to 0.249 A.", True),
        (
            {"mode": "cv", "setpoint": 4.0},
            (
                "The load pulls the source down toward 4 V and draws whatever current that"
                " takes."
            ),
            True,
        ),
        (
            {"mode": "cv", "allowed": (0, 6.0)},
            f"{FREELY} voltage without asking, to anything from 0 to 6 V. {ONLY_TRIPS}",
            True,
        ),
        ({"mode": "cr", "setpoint": 50.0}, "The load acts as a 50 Ω resistor.", True),
        (
            {"mode": "cr", "allowed": (0.05, 7500)},
            (
                f"{FREELY} resistance without asking, to anything from 0.05 to 7500 Ω."
                f" {ONLY_TRIPS}"
            ),
            True,
        ),
        (
            {"mode": "cp", "setpoint": 0.5},
            "The load draws 0.5 W, so its current rises as the voltage falls.",
            True,
        ),
        (
            {"mode": "cp", "allowed": (0, 1.5)},
            f"{FREELY} power without asking, up to 1.5 W.",
            True,
        ),
        (
            {"levels": Levels(1000.001, 0.25, 1.5)},
            (
                "The load turns its own input off within a second once it sees 1000.001 V"
                " or 0.25 A, or more than 1.5 W. More can flow until then, so limit the"
                " source too."
            ),
            True,
        ),
        (
            {"timer_s": 600.0},
            (
                "Beamfind turns the input off after 600 s. It can do that only while"
                " Beamfind is running, the computer is awake and the USB link is up."
            ),
            True,
        ),
        ({"timer_s": "none"}, "Beamfind won't turn the input off by itself.", True),
        (
            {"tripped": ["ocp"]},
            (
                "The load tripped on over-current earlier. Turning the input on clears that"
                " trip."
            ),
            True,
        ),
        (
            {"unread": ["ocp"]},
            (
                "The load's over-current trip flag couldn't be read. If it has tripped,"
                " turning the input on clears that."
            ),
            True,
        ),
        (
            {"policy": LIMITS, "levels": Levels(150.0, 20.0, 300.0)},
            "No power limit is set, so the L1's 300 W rating applies.",
            True,
        ),
        (
            {"policy": LIMITS},
            "No power limit is set, so the L1's 300 W rating applies.",
            False,
        ),
    ],
)
def test_the_notes_are_written_by_the_server(changes, line, shown):
    asked = {
        "policy": {"volts": 30, "amps": 2, "watts": 30},
        "mode": "cc",
        "setpoint": 0.1,
        "levels": Levels(6.0, 0.25, 1.5),
        "allowed": (0, 0.249),
        "timer_s": 60.0,
        "tripped": [],
        "unread": [],
        "trip_time": "a second",
        "at_level": {"volts", "amps"},
    }
    row = replace(ROW, volts_step=0.001, amps_step=0.001, watts_step=0.001)
    assert (line in input_on_notes(row, **asked | changes)) == shown
