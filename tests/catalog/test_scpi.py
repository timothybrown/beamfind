import json
from pathlib import Path

import jsonschema
import pytest
from pydantic import ValidationError

from beamfind.catalog.model import Catalog, Entry, Form, load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, quantize, refusal, render
from beamfind.config import ConfigError
from beamfind.effects import Effect

MINI = Path(__file__).with_name("mini.json")


@pytest.fixture(scope="module")
def cat():
    return load_catalog(MINI)


def mini_data() -> dict:
    return json.loads(MINI.read_text(encoding="utf-8"))


def entry_data(data: dict, entry_id: str) -> dict:
    return next(e for e in data["entries"] if e["id"] == entry_id)


def write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def load_changed(tmp_path: Path, change) -> Catalog:
    """Load mini.json after ``change(data)`` has edited it."""
    data = mini_data()
    change(data)
    return load_catalog(write(tmp_path, data))


def setting(entry_id: str, path: str, value):
    """A change that sets entry ``entry_id``'s ``path`` (such as "set.wire") to ``value``."""
    *parents, key = path.split(".")

    def change(data):
        target = entry_data(data, entry_id)
        for part in parents:
            target = target[part]
        target[key] = value

    return change


def refused(cat, text) -> CommandRefused:
    with pytest.raises(CommandRefused) as e:
        parse(cat, text)
    return e.value


# Parsing headers


def test_short_long_and_optional_forms(cat):
    for text in [
        "VOLT 5",
        "voltage 5",
        "SOUR:VOLT:LEV:IMM:AMPL 5",
        "volt:ampl 5",
        ":VOLT 5",
    ]:
        assert parse(cat, text).args["volts"] == 5.0


@pytest.mark.parametrize(
    "text",
    ["VOLTA 5", "SOUR:VOLT:LEVE 5", "VOLT:AMPLI 5", "VOLT1 5", "::VOLT 5", "VOLT: 5"],
)
def test_nothing_between_short_and_long_forms(cat, text):
    assert "not catalogued yet" in refused(cat, text).reason


def test_inst_comb_is_not_a_valid_short_form(cat):
    e = refused(cat, "INST:COMB?")
    assert "INSTrument:COMbine" in e.suggestions
    assert len(e.suggestions) == 3


def test_query_and_set_forms(cat):
    v = cat.entry("source.voltage")
    p = parse(cat, "volt?")
    assert (p.entry, p.kind, p.form, p.args, p.text) == (
        v,
        "query",
        v.query,
        {},
        "volt?",
    )
    assert parse(cat, "VOLT 5").kind == "set"
    assert "no set form" in refused(cat, "INST:COM").reason
    # A program code can be a question without a mark, if only the driver sends it.
    unmarked = v.model_dump(mode="json") | {"pattern": "U0X", "set": None}
    unmarked["query"] |= {"wire": "U0X", "internal": "a test"}
    data = mini_data() | {"entries": [unmarked]}
    assert parse(Catalog.model_validate(data), "u0x").kind == "query"
    for wrong in ({"internal": None}, {"wire": "READ"}):  # the second lost its mark
        entry = unmarked | {"query": unmarked["query"] | wrong}
        entry["pattern"] = wrong.get("wire", "U0X")
        with pytest.raises(ValidationError, match="nothing tells it from a setting"):
            Catalog.model_validate(data | {"entries": [entry]})


@pytest.mark.parametrize(
    "text,reason",
    [
        ("VOLT", "VOLT takes 1 argument, not 0"),
        ("VOLT 5,6", "VOLT takes 1 argument, not 2"),
        ("VOLT 5,", "VOLT takes 1 argument, not 2"),
        ("VOLT? 5", "VOLT? takes 0 arguments, not 1"),
        ('DISP:TEXT "a","b"', "DISP:TEXT takes 1 argument, not 2"),
    ],
)
def test_wrong_number_of_arguments(cat, text, reason):
    assert refused(cat, text).reason == reason


@pytest.mark.parametrize(
    "text,reason",
    [
        ("", "empty"),
        ("   ", "empty"),
        (":", "empty"),
        ("  :  ", "empty"),
        ("?", "not catalogued yet"),
    ],
)
def test_empty_refused(cat, text, reason):
    assert reason in refused(cat, text).reason


# Arguments


@pytest.mark.parametrize(
    "text",
    [
        *("VOLT 5kV", "VOLT MAX", "VOLT DEF", "VOLT 5 V", "VOLT 40", "VOLT 5e0"),
        *("VOLT nan", "VOLT inf", "VOLT 30.0000006", "VOLT -1", "VOLT 0x5", "VOLT ."),
        "VOLT ?",
        "VOLT " + "9" * 400,  # a float that overflows to inf
    ],
)
def test_safety_arguments(cat, text):
    assert refused(cat, text).reason.startswith("volts: ")


@pytest.mark.parametrize(
    "text,volts",
    [("VOLT 5.", 5.0), ("VOLT .5", 0.5), ("VOLT +12.25", 12.25), ("VOLT -0", 0.0)],
)
def test_plain_decimal_numbers(cat, text, volts):
    assert parse(cat, text).args["volts"] == volts


def test_checks_the_quantized_value(cat):
    assert parse(cat, "VOLT 30.0000004").args["volts"] == 30.0


def test_quantize():
    assert quantize(1.23456749) == 1.234567
    assert quantize(1.2345675001) == 1.234568
    assert str(quantize(-0.0000001)) == "0.0"  # no negative zero


@pytest.mark.parametrize(
    "text",
    ["VOLT 5\nOUTP ON", "VOLT 5\r", "VOLT\t5", "VOLT 5\x00", "VOLT 5\x7f", "VOLT 5µ"],
)
def test_control_characters_refused(cat, text):
    assert "printable ASCII" in refused(cat, text).reason


@pytest.mark.parametrize(
    "text", ["A" * 100_000, "VOLT:" * 20_000, "VOLT " + "x" * 100_000]
)
def test_huge_text_refused_with_a_short_reason(cat, text):
    assert len(refused(cat, text).reason) < 200


def test_compound_refused(cat):
    assert "one command" in refused(cat, "OUTP ON;:VOLT 30").reason
    assert "one command" in refused(cat, "VOLT 5;").reason


@pytest.mark.parametrize(
    "text,state",
    [
        ("OUTP ON", True),
        ("outp on", True),
        ("OUTP 1", True),
        ("OUTP OFF", False),
        ("OUTP 0", False),
    ],
)
def test_bool_argument(cat, text, state):
    p = parse(cat, text)
    assert p.args == {"state": state}
    assert render(p.form, p.args) == ("OUTPUT ON" if state else "OUTPUT OFF")


@pytest.mark.parametrize("text", ["OUTP 2", "OUTP TRUE", "OUTP O"])
def test_bool_argument_refused(cat, text):
    assert refused(cat, text).reason.startswith("state: ")


def test_parse_leaves_internal_to_the_caller(cat):
    p = parse(cat, "OUTP ON")
    assert p.form.internal == "use supply_output_on or supply_output_off"


def test_string_argument(cat):
    # Commas and single quotes stay inside the string.
    p = parse(cat, "DISP:TEXT \"a,b c 'd'\"")
    assert (
        p.args["text"] == "a,b c 'd'"
        and render(p.form, p.args) == "DISPLAY:TEXT \"a,b c 'd'\""
    )


@pytest.mark.parametrize(
    "text,char",
    [
        # Supersedes Task 6's test, which sent "a,b;c 'd'" with its ';'.
        ("DISP:TEXT \"a,b;c 'd'\"", ";"),
        ('DISP:TEXT "x;OUTP ON;"', ";"),  # Task 20's review probes
        ('DISP:TEXT "a"";OUTP ON;"', ";"),
        ('DISP:TEXT "say ""hi"""', '"'),
        ("DISP:TEXT 'say \"hi\"'", '"'),
        ("DISP:TEXT 'a;b'", ";"),
    ],
)
def test_string_refuses_semicolons_and_double_quotes(cat, text, char):
    """Ruling R48: until a bench test shows the firmware keeps ';' and '"' inside a
    quoted string, neither goes out in one, in any catalog: a firmware that splits at
    ';' before honouring quotes would run what follows as a second command."""
    reason = refused(cat, text).reason
    assert reason.startswith("text: ") and repr(char) in reason


@pytest.mark.parametrize("value", ["a;b", 'say "hi"', ";", '"'])
def test_render_refuses_semicolons_and_double_quotes_in_a_string(cat, value):
    with pytest.raises(CommandRefused, match="text: "):
        render(cat.entry("display.text").set, {"text": value})


@pytest.mark.parametrize(
    "text,value,wire",
    [
        ("DISP:TEXT 'it''s'", "it's", 'DISPLAY:TEXT "it\'s"'),
        ('DISP:WIND:TEXT:DATA    ""', "", 'DISPLAY:TEXT ""'),
        (
            "DISP:TEXT " + '"' + "x" * 48 + '"',
            "x" * 48,
            'DISPLAY:TEXT "' + "x" * 48 + '"',
        ),
    ],
)
def test_string_quotes(cat, text, value, wire):
    p = parse(cat, text)
    assert p.args["text"] == value and render(p.form, p.args) == wire


@pytest.mark.parametrize(
    "text",
    [
        *('DISP:TEXT "x" junk', 'DISP:TEXT "unterminated', 'DISP:TEXT "a;b'),
        *("DISP:TEXT " + '"' + "x" * 49 + '"', "DISP:TEXT bare", 'DISP:TEXT "a"b"'),
        "DISP:TEXT 'mixed\"",
    ],
)
def test_string_argument_refused(cat, text):
    assert refused(cat, text).reason.startswith("text: ")


KINDS = {
    "model": "kinds",
    "dialect": "scpi",
    "entries": [
        {
            "id": "test.kinds",
            "header": "TEST:KINDs",
            "page": "1",
            "group": "Test",
            "description": "One argument of each remaining type.",
            "pattern": "TEST:KINDs",
            "set": {
                "wire": "TEST:KINDS",
                "effect": "CONFIGURE",
                "args": [
                    {
                        "name": "mode",
                        "type": "enum",
                        "values": ["SERies", "PARallel", "RCL0"],
                    },
                    {"name": "count", "type": "int", "min": 1, "max": 10},
                    {
                        "name": "channel",
                        "type": "channel",
                        "values": ["CH1", "CH2", "ALL"],
                        "optional": True,
                    },
                ],
            },
        },
        {
            "id": "common.idn",
            "header": "*IDN?",
            "page": "2",
            "group": "Common",
            "description": "Identifies the instrument.",
            "pattern": "*IDN",
            "query": {"wire": "*IDN?", "effect": "PASSIVE", "reply": "line"},
        },
    ],
}


@pytest.mark.parametrize(
    "text,args,wire",
    [
        ("TEST:KIND ser,3", {"mode": "SERIES", "count": 3}, "TEST:KINDS SERIES,3"),
        (
            "test:kinds Parallel , +3 , ch2",
            {"mode": "PARALLEL", "count": 3, "channel": "CH2"},
            "TEST:KINDS PARALLEL,3,CH2",
        ),
        (
            "TEST:KIND rcl0,10,ALL",
            {"mode": "RCL0", "count": 10, "channel": "ALL"},
            "TEST:KINDS RCL0,10,ALL",
        ),
    ],
)
def test_enum_int_and_channel_arguments(text, args, wire):
    kinds = Catalog.model_validate(KINDS)
    p = parse(kinds, text)
    assert p.args == args and render(p.form, p.args) == wire


@pytest.mark.parametrize(
    "text,reason",
    [
        ("TEST:KIND SERI,3", "mode: 'SERI' isn't one of SERies, PARallel, RCL0"),
        ("TEST:KIND ,3", "mode: '' isn't one of"),
        ("TEST:KIND SER,3.0", "count: '3.0' isn't a whole number"),
        ("TEST:KIND SER,11", "count: 11 is above the maximum, 10"),
        ("TEST:KIND SER,0", "count: 0 is below the minimum, 1"),
        ("TEST:KIND SER,3,CH4", "channel: 'CH4' isn't one of"),
        ("TEST:KIND SER", "TEST:KIND takes 2 to 3 arguments, not 1"),
        ("TEST:KIND SER,3,CH1,1", "TEST:KIND takes 2 to 3 arguments, not 4"),
        ("TEST:KIND SER," + "9" * 5000, "too many digits"),  # more than int() converts
    ],
)
def test_enum_int_and_channel_arguments_refused(text, reason):
    assert reason in refused(Catalog.model_validate(KINDS), text).reason


@pytest.mark.parametrize("text", ["*IDN?", "*idn?", ":*IDN?", " *IDN? "])
def test_common_command(text):
    p = parse(Catalog.model_validate(KINDS), text)
    assert p.entry.id == "common.idn" and render(p.form, p.args) == "*IDN?"


@pytest.mark.parametrize("text", ["*ID?", "*IDNX?", "*IDN:X?", "IDN?", "**IDN?"])
def test_common_command_refused(text):
    assert "not catalogued yet" in refused(Catalog.model_validate(KINDS), text).reason
    assert "no set form" in refused(Catalog.model_validate(KINDS), "*IDN").reason


# Rendering


def test_render_uses_wire(cat):
    v = cat.entry("source.voltage")
    assert render(v.set, {"volts": 5.0}) == "VOLTAGE 5"
    assert render(v.set, {"volts": 0.0000001}) == "VOLTAGE 0"
    assert render(v.set, {"volts": 12.3456789}) == "VOLTAGE 12.345679"
    assert render(v.set, {"volts": 20}) == "VOLTAGE 20"
    assert render(cat.entry("instrument.combine").query, {}) == "INSTRUMENT:COMBINE?"


@pytest.mark.parametrize(
    "args,error",
    [
        *(({"volts": 40.0}, CommandRefused), ({"volts": -0.5}, CommandRefused)),
        *(
            ({"volts": float("nan")}, CommandRefused),
            ({"volts": float("inf")}, CommandRefused),
        ),
        *(({"volts": True}, TypeError), ({"volts": "5"}, TypeError), ({}, ValueError)),
    ],
)
def test_render_refuses_what_parse_would(cat, args, error):
    with pytest.raises(error):
        render(cat.entry("source.voltage").set, args)


def test_render_infix_needs_an_int(cat):
    form = cat.entry("status.isum.condition").query
    for value in [2.0, True, "2", None]:
        with pytest.raises(TypeError):
            render(form, {"x": value})


def test_render_refuses_control_characters(cat):
    with pytest.raises(CommandRefused):
        render(cat.entry("display.text").set, {"text": "hi\nOUTPUT ON"})


def test_render_optional_arguments():
    form = Catalog.model_validate(KINDS).entry("test.kinds").set
    assert render(form, {"mode": "SER", "count": 2}) == "TEST:KINDS SERIES,2"
    with pytest.raises(ValueError):
        render(form, {"mode": "SER", "channel": "CH1"})  # count left out, channel given


def test_infix(cat):
    p = parse(cat, "STAT:OPER:INST:ISUM2:COND?")
    assert (
        p.args == {"x": 2}
        and render(p.form, p.args) == "STATUS:OPERATION:INSTRUMENT:ISUMMARY2:CONDITION?"
    )
    assert parse(cat, "status:operation:instrument:isummary3:condition?").args == {
        "x": 3
    }


@pytest.mark.parametrize(
    "text,reason",
    [
        ("STAT:OPER:INST:ISUM4:COND?", "<x> is 4; use 1 to 3"),
        ("STAT:OPER:INST:ISUM0:COND?", "<x> is 0; use 1 to 3"),
        ("STAT:OPER:INST:ISUM:COND?", "not catalogued yet"),
        ("STAT:OPER:INST:ISUMM2:COND?", "not catalogued yet"),
        ("STAT:OPER:INST:ISUM" + "9" * 5000 + ":COND?", "not catalogued yet"),
    ],
)
def test_infix_refused(cat, text, reason):
    assert reason in refused(cat, text).reason


# Ambiguity and refusals


def test_ambiguous_optional_paths_refused(cat):
    reason = refused(cat, "STAT:OPER:INST?").reason
    assert "ambiguous" in reason
    assert "STATus:OPERation:INSTrument[:ENABle]" in reason
    assert "STATus:OPERation:INSTrument[:EVENt]" in reason
    assert (
        parse(cat, "STAT:OPER:INST:EVEN?").entry.id
        == "status.operation.instrument.event"
    )
    assert (
        parse(cat, "STAT:OPER:INST:ENAB?").entry.id
        == "status.operation.instrument.enable"
    )


def test_ambiguous_but_all_refused_gives_the_reason(cat):
    e = refused(cat, "VOLT:TRIG 5")
    assert e.reason == "triggered levels aren't available in plan 1"
    assert "ambiguous" not in e.reason
    assert (
        refused(cat, "VOLT:LEV:TRIG 5").reason
        == "triggered levels aren't available in plan 1"
    )


def test_refused_entry(cat):
    e = refused(cat, "SYST:KEY 22")
    assert "key press" in e.reason
    assert "SYSTem:KEY" in e.suggestions


def test_refuse_when(cat):
    p = parse(cat, "VOLT 5")
    assert "supply_set_live" in refusal(p, {"selected_channel_live": True})
    assert refusal(p, {"selected_channel_live": False}) is None
    assert refusal(p, {}) == "state unknown: selected_channel_live"
    assert refusal(parse(cat, "VOLT?"), {}) is None


# Loading


def test_effect_names_on_disk(tmp_path, cat):
    def effect(value):
        return lambda data: entry_data(data, "source.voltage")["set"].update(
            effect=value
        )

    assert (
        load_changed(tmp_path, effect("ENERGIZE")).entry("source.voltage").set.effect
        is Effect.ENERGIZE
    )
    for bad in [2, "LOUD", "energize", True]:
        with pytest.raises(ConfigError, match=r"entries\.0\.set\.effect"):
            load_changed(tmp_path, effect(bad))
    assert cat.entry("output.state").set.model_dump(mode="json")["effect"] == "ENERGIZE"


def test_effect_is_required(tmp_path):
    def drop(data):
        del entry_data(data, "instrument.combine")["query"]["effect"]

    with pytest.raises(
        ConfigError,
        match=r"entries\.1\.query\.effect \(instrument\.combine\): Field required",
    ):
        load_changed(tmp_path, drop)


def test_round_trip(cat):
    assert Catalog.model_validate(json.loads(cat.model_dump_json())) == cat


def test_load_rejects_infix_mismatch(tmp_path):
    def no_infixes(data):
        del entry_data(data, "status.isum.condition")["infixes"]

    def unused_infix(data):
        entry_data(data, "source.voltage")["infixes"] = {"y": [1, 2]}

    def unknown_wire_infix(data):
        entry_data(data, "source.voltage")["query"]["wire"] = "VOLTAGE{y}?"

    def wire_drops_infix(data):
        entry_data(data, "status.isum.condition")["query"]["wire"] = (
            "STATUS:OPERATION:INSTRUMENT:ISUMMARY1:CONDITION?"
        )

    for change, match in [
        (no_infixes, r"<x>.*infixes"),
        (unused_infix, r"infixes.*'y'.*pattern"),
        (unknown_wire_infix, r"\{y\}"),
        (wire_drops_infix, r"\{x\}"),
    ]:
        with pytest.raises(ConfigError, match=match):
            load_changed(tmp_path, change)


def test_load_rejects_duplicate_wire_and_unknown_predicate(tmp_path):
    def duplicate_wire(data):
        entry_data(data, "status.operation.instrument.event")["query"]["wire"] = (
            "STATUS:OPERATION:INSTRUMENT:ENABLE?"
        )

    def unknown_predicate(data):
        entry_data(data, "source.voltage")["set"]["refuse_when"] = {
            "output_live": "it's on"
        }

    def duplicate_id(data):
        entry_data(data, "display.text")["id"] = "source.voltage"

    for change, match in [
        (duplicate_wire, r"STATUS:OPERATION:INSTRUMENT:ENABLE\?"),
        (unknown_predicate, r"output_live"),
        (duplicate_id, r"duplicate.*source\.voltage"),
    ]:
        with pytest.raises(ConfigError, match=match):
            load_changed(tmp_path, change)


@pytest.mark.parametrize(
    "pattern",
    [
        *("VOLTage[LEVel:]", "[:SOURce]VOLTage", "[SOURce]:VOLTage", "VOLTage:[LEVel]"),
        *("VOLTage::LEVel", "VOLT age", "voltage", "VOLTage[:LEVel", "[SOURce:]", ""),
        *("VOLTage?", "*idn", "VOLTage:<x>", "VOLTage[:LEVel<x>]"),
    ],
)
def test_load_rejects_malformed_patterns(tmp_path, pattern):
    def change(data):
        entry_data(data, "source.voltage")["pattern"] = pattern

    with pytest.raises(ConfigError, match=r"entries\.0\.pattern"):
        load_changed(tmp_path, change)


@pytest.mark.parametrize(
    "arg,match",
    [
        ({"name": "m", "type": "enum"}, "values"),
        ({"name": "m", "type": "channel", "values": []}, "values"),
        ({"name": "m", "type": "enum", "values": ["on"]}, "values"),
        ({"name": "t", "type": "string"}, "max_len"),
        ({"name": "volts", "type": "number"}, "unique"),
        *(
            ({"name": "m", "type": "enum", "values": ["SERies", "SERial"]}, "SER"),
            ({"name": "m", "type": "enum", "values": ["PARallel", "PAR"]}, "PAR"),
            ({"name": "m", "type": "channel", "values": ["CH1", "CH1"]}, "CH1"),
        ),
        *(
            (
                {
                    "name": "m",
                    "type": "enum",
                    "values": ["MAXimum", "MINimum"],
                    "min": 0,
                    "max": 1,
                    "safety": True,
                },
                "number or int",
            ),
            (
                {
                    "name": "t",
                    "type": "string",
                    "max_len": 5,
                    "min": 0,
                    "max": 1,
                    "safety": True,
                },
                "number or int",
            ),
            (
                {"name": "b", "type": "bool", "min": 0, "max": 1, "safety": True},
                "number or int",
            ),
            (
                {"name": "v", "type": "number", "min": 0, "safety": True},
                "both min and max",
            ),
            (
                {"name": "v", "type": "number", "max": 5, "safety": True},
                "both min and max",
            ),
            ({"name": "n", "type": "int", "safety": True}, "both min and max"),
        ),
    ],
)
def test_load_rejects_malformed_arguments(tmp_path, arg, match):
    def change(data):
        entry_data(data, "source.voltage")["set"]["args"].append(arg)

    with pytest.raises(ConfigError, match=match):
        load_changed(tmp_path, change)


def test_load_rejects_optional_before_required(tmp_path):
    def change(data):
        args = entry_data(data, "source.voltage")["set"]["args"]
        args[0]["optional"] = True
        args.append({"name": "amps", "type": "number"})

    with pytest.raises(ConfigError, match="optional"):
        load_changed(tmp_path, change)


def test_load_rejects_duplicate_json_keys(tmp_path):
    text = MINI.read_text(encoding="utf-8").replace(
        '"effect": "CONFIGURE",', '"effect": "CONFIGURE", "effect": "PASSIVE",', 1
    )
    path = tmp_path / "catalog.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=r"catalog\.json.*duplicate key 'effect'"):
        load_catalog(path)


def test_load_rejects_non_finite_limits(tmp_path):
    text = MINI.read_text(encoding="utf-8").replace('"max": 30', '"max": NaN', 1)
    path = tmp_path / "catalog.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=r"max"):
        load_catalog(path)


def test_load_rejects_unknown_keys_and_unreadable_files(tmp_path):
    def extra(data):
        entry_data(data, "source.voltage")["set"]["safe"] = True

    with pytest.raises(ConfigError, match=r"set\.safe"):
        load_changed(tmp_path, extra)
    with pytest.raises(ConfigError, match="can't read"):
        load_catalog(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"bad\.json.*line 1"):
        load_catalog(bad)


def test_entry_lookup(cat):
    assert cat.entry("display.text").set.wire == "DISPLAY:TEXT"
    with pytest.raises(KeyError):
        cat.entry("no.such.entry")


def test_form_defaults():
    form = Form(wire="X?", effect=Effect.PASSIVE)
    assert (form.args, form.max_bytes, form.deadline_s, form.refuse_when) == (
        [],
        65536,
        2.0,
        {},
    )


def test_safety_int_with_both_limits_loads(tmp_path):
    def change(data):
        entry_data(data, "source.voltage")["set"]["args"].append(
            {"name": "n", "type": "int", "min": 0, "max": 5, "safety": True}
        )

    assert load_changed(tmp_path, change).entry("source.voltage").set.args[1].safety


# Review round 1: fail closed on refusals


@pytest.mark.parametrize(
    "change",
    [
        setting("system.key", "refused", ""),
        setting("system.key", "refused", "   "),
        setting("voltage.triggered", "set.refused", ""),
        setting("output.state", "set.internal", ""),
        setting("source.voltage", "set.refuse_when", {"selected_channel_live": ""}),
    ],
)
def test_load_rejects_blank_reasons(tmp_path, change):
    with pytest.raises(ConfigError, match="blank"):
        load_changed(tmp_path, change)


KEY_FORM = {
    "wire": "SYSTEM:KEY",
    "effect": "FORBIDDEN",
    "args": [{"name": "key", "type": "int", "min": 0, "max": 99}],
}


def test_blank_reason_still_refuses_if_the_model_is_bypassed(tmp_path, cat):
    bypassed = cat.model_copy(deep=True)
    form = bypassed.entry("voltage.level.triggered").set
    form.refused = ""  # assignment isn't validated
    with pytest.raises(CommandRefused):
        parse(bypassed, "VOLT:LEV:TRIG")
    with pytest.raises(CommandRefused):
        render(form, {})
    keyed = load_changed(tmp_path, setting("system.key", "set", KEY_FORM))
    bypassed = keyed.model_copy(deep=True)
    bypassed.entry(
        "system.key"
    ).refused = ""  # an entry refused as a whole, with a form
    with pytest.raises(CommandRefused):
        parse(bypassed, "SYST:KEY 22")


def test_refuse_when_fails_closed(cat):
    p = parse(cat, "VOLT 5")
    assert refusal(p, {"selected_channel_live": None}) == (
        "state unknown: selected_channel_live"
    )
    for value in [0, 1, "", "no"]:
        with pytest.raises(TypeError):
            refusal(p, {"selected_channel_live": value})


# Review round 1: render refuses what can't be sent


@pytest.mark.parametrize("x", [-1, 0, 4])
def test_render_checks_the_infix_range(cat, x):
    with pytest.raises(CommandRefused, match="1 to 3"):
        render(cat.entry("status.isum.condition").query, {"x": x})


def test_render_needs_a_loaded_form_for_an_infix():
    form = Form(wire="X{x}?", effect=Effect.PASSIVE, reply="line")
    with pytest.raises(CommandRefused, match="range"):
        render(form, {"x": 1})


def test_render_refuses_unknown_arguments(cat):
    with pytest.raises(ValueError, match="amps"):
        render(cat.entry("source.voltage").set, {"volts": 5.0, "amps": 1.0})
    with pytest.raises(ValueError, match="'x'"):
        render(cat.entry("source.voltage").query, {"x": 1})


def test_render_refuses_refused_forms(tmp_path, cat):
    with pytest.raises(CommandRefused, match="triggered levels"):
        render(cat.entry("voltage.triggered").set, {})
    keyed = load_changed(tmp_path, setting("system.key", "set", KEY_FORM))
    with pytest.raises(CommandRefused, match="key presses"):
        render(keyed.entry("system.key").set, {"key": 22})
    with pytest.raises(CommandRefused, match="key presses"):
        parse(keyed, "SYST:KEY 22")


# Review round 1: wires are checked when the catalog loads


def _glued(wire: str, *args: dict):
    """A set with ``args``, each a number with two decimals but for what it changes."""
    number = {"name": "volts", "type": "number", "decimals": 2}
    form = {"wire": wire, "effect": "CONFIGURE", "args": [number | a for a in args]}
    return setting("source.voltage", "set", form)


@pytest.mark.parametrize(
    "change,match",
    [
        (setting("source.voltage", "query.wire", "VOLTAGE"), r"query wire.*'\?'"),
        (setting("source.voltage", "query.wire", "VOLTAGE??"), r"query wire.*'\?'"),
        (setting("source.voltage", "set.wire", "VOLTAGE?"), r"set wire.*'\?'"),
        (setting("source.voltage", "set.wire", "VOLTAGE;OUTPUT"), "header alone"),
        (setting("source.voltage", "set.wire", "VOLTAGE "), "header alone"),
        (setting("source.voltage", "set.wire", "SOURCE: VOLTAGE"), "header alone"),
        (setting("source.voltage", "set.wire", "VOLTAGE\n"), "header alone"),
        (setting("instrument.combine", "query.reply", "none"), "reply"),
        (setting("source.voltage", "set.wire", "CURRENT"), "doesn't spell"),
        (setting("source.voltage", "set.wire", "VOLT"), "doesn't spell"),
        # Any case of the long form is allowed (Plan 2, Task 1), but not the short form.
        (setting("source.voltage", "set.wire", "Volt"), "doesn't spell"),
        (setting("source.voltage", "set.wire", "VOLTage:LEV"), "doesn't spell"),
        # One colon may lead, as some manuals print it. No other may be extra.
        (setting("source.voltage", "set.wire", "::VOLTAGE"), "doesn't spell"),
        (setting("source.voltage", "set.wire", "VOLTAGE:"), "doesn't spell"),
        # It goes out with the wire, so a citation without it names another text.
        (
            setting(
                "source.voltage",
                "query",
                {
                    "wire": ":VOLTAGE?",
                    "effect": "PASSIVE",
                    "reply": "line",
                    "manual_by_profile": {"a": {"VOLTAGE?": "Acme PG p. 7"}},
                },
            ),
            r"'VOLTAGE\?' isn't a rendering of :VOLTAGE\?",
        ),
        # Decimals are for a number glued to its wire: a colon, and it alone after it.
        (_glued("VOLTAGE", {}), "one number after"),
        (_glued("VOLTAGE:", {}, {}), "one number after"),
        (_glued("VOLTAGE:", {"optional": True}), "one number after"),
        (_glued("VOLTAGE:", {"type": "int"}), "one number after"),
        (setting("voltage.triggered", "set.wire", "VOLTAGE:LEVEL"), "doesn't spell"),
        (
            setting(
                "status.isum.condition",
                "query.wire",
                "STATUS:OPERATION:INSTRUMENT:ISUMMARY1{x}:CONDITION?",
            ),
            "doesn't spell",
        ),
        (
            setting(
                "status.operation.instrument.enable",
                "query.wire",
                "STATUS:OPERATION:INSTRUMENT?",
            ),
            r"also matches status\.operation\.instrument\.event",
        ),
    ],
)
def test_load_checks_wires(tmp_path, change, match):
    with pytest.raises(ConfigError, match=match):
        load_changed(tmp_path, change)


def test_wires_may_keep_optional_nodes(tmp_path):
    change = setting("source.voltage", "set.wire", "SOURCE:VOLTAGE:LEVEL")
    assert load_changed(tmp_path, change).entry("source.voltage").set.wire == (
        "SOURCE:VOLTAGE:LEVEL"
    )


@pytest.mark.parametrize("bounds", [[3, 1], [-1, 3]])
def test_load_rejects_bad_infix_ranges(tmp_path, bounds):
    with pytest.raises(ConfigError, match="<x>"):
        load_changed(
            tmp_path, setting("status.isum.condition", "infixes", {"x": bounds})
        )


def test_a_form_object_belongs_to_one_entry():
    form = Form(wire="X", effect=Effect.CONFIGURE)
    fields = {
        "header": "X",
        "page": "1",
        "group": "G",
        "description": "D",
        "pattern": "X",
    }
    Entry(id="refused", set=form, refused="no", **fields)
    with pytest.raises(ValidationError, match="one entry"):
        Entry(id="allowed", set=form, **fields)
    with pytest.raises(CommandRefused, match="no"):
        render(form, {})


def test_effect_schema_matches_what_it_serializes():
    """Ledger carry from Task 18: an effect is written as its name ("ENERGIZE"), so
    the JSON schema says names too; every form of the 2230's catalog, serialized,
    validates against Form's schema."""
    schema = Form.model_json_schema()
    effect = schema["properties"]["effect"]
    assert effect["type"] == "string"
    assert effect["enum"] == list(Effect.__members__)
    catalog = load_catalog(
        Path(__file__).resolve().parents[2] / "catalogs" / "keithley2230.json"
    )
    seen = set()
    for entry in catalog.entries:
        for form in (entry.set, entry.query):
            if form is not None:
                dumped = form.model_dump(mode="json")
                jsonschema.validate(dumped, schema)
                seen.add(dumped["effect"])
    assert {"PASSIVE", "CONFIGURE", "ENERGIZE", "DESTRUCTIVE"} <= seen
    # A name read back is the effect, and a number isn't one.
    assert Form.model_validate({"wire": "X", "effect": "ENERGIZE"}).effect is (
        Effect.ENERGIZE
    )
    with pytest.raises(ValidationError):
        Form.model_validate({"wire": "X", "effect": 2})


# Plan 2, Task 1: NR3 numbers and Tek's capitals in wires

# A scope setting in NR3 (Prog 2-170), added to mini.json. Its limits are the test's.
SCALE = {
    "id": "horizontal.scale",
    "header": "HORizontal:SCAle",
    "page": "2-170",
    "group": "Horizontal",
    "description": "Sets or queries the time per division.",
    "pattern": "HORizontal:SCAle",
    "set": {
        "wire": "HORIZONTAL:SCALE",
        "effect": "CONFIGURE",
        "args": [
            {
                "name": "seconds",
                "type": "number",
                "unit": "s",
                "min": 1e-9,
                "max": 1000,
                "nr3": True,
            }
        ],
    },
    "query": {"wire": "HORIZONTAL:SCALE?", "effect": "PASSIVE", "reply": "line"},
}


def with_scale(**arg_changes) -> Catalog:
    """mini.json with SCALE, its argument changed by ``arg_changes``."""
    data = mini_data()
    entry = json.loads(json.dumps(SCALE))
    entry["set"]["args"][0] |= arg_changes
    data["entries"].append(entry)
    return Catalog.model_validate(data)


@pytest.fixture(scope="module")
def scope_cat():
    return with_scale()


def test_nr3_argument_renders_nr3(scope_cat):
    form = scope_cat.entry("horizontal.scale").set
    assert render(form, {"seconds": 4e-9}) == "HORIZONTAL:SCALE 4.000000E-09"
    assert render(form, {"seconds": 0.02}) == "HORIZONTAL:SCALE 2.000000E-02"
    assert render(form, {"seconds": 5}) == "HORIZONTAL:SCALE 5.000000E+00"
    assert render(form, {"seconds": 1000}) == "HORIZONTAL:SCALE 1.000000E+03"
    signed = with_scale(min=-1).entry("horizontal.scale").set
    assert render(signed, {"seconds": -0.0}) == "HORIZONTAL:SCALE 0.000000E+00"
    assert render(signed, {"seconds": -4e-9}) == "HORIZONTAL:SCALE -4.000000E-09"
    # Seven significant digits go out, and what goes out parses back to that value.
    sent = render(form, {"seconds": 1.23456789e-6})
    assert sent == "HORIZONTAL:SCALE 1.234568E-06"
    assert parse(scope_cat, sent).args == {"seconds": 1.234568e-6}


@pytest.mark.parametrize(
    "value,error",
    [
        *((float("nan"), CommandRefused), (float("inf"), CommandRefused)),
        *((-float("inf"), CommandRefused), (10**400, CommandRefused)),
        *((9.9e-10, CommandRefused), (1000.001, CommandRefused)),
        *((True, TypeError), ("4e-9", TypeError), (None, TypeError)),
    ],
)
def test_nr3_render_refuses_what_parse_would(scope_cat, value, error):
    with pytest.raises(error):
        render(scope_cat.entry("horizontal.scale").set, {"seconds": value})


def accepts(cat: Catalog, value: float) -> tuple[bool, bool]:
    """Whether render accepts ``value`` for SCALE, and whether parse accepts it
    written as Python writes it."""
    outcomes = []
    for attempt in (
        lambda: render(cat.entry("horizontal.scale").set, {"seconds": value}),
        lambda: parse(cat, f"HOR:SCA {value!r}"),
    ):
        try:
            attempt()
            outcomes.append(True)
        except CommandRefused:
            outcomes.append(False)
    return outcomes[0], outcomes[1]


@pytest.mark.parametrize(
    "value,accepted",
    [
        (1000.0004, True),  # sent as 1.000000E+03, the maximum
        (1000.0006, False),  # sent as 1.000001E+03
        (9.9999996e-10, True),  # sent as 1.000000E-09, the minimum
        (9.999994e-10, False),  # sent as 9.999994E-10
        (1000.0001, True),
        (1e-9, True),
    ],
)
def test_nr3_rounds_to_what_is_sent_before_the_limits(scope_cat, value, accepted):
    """Fix round 1: like a plain number's quantizing, an NR3 value is rounded to the
    seven significant digits sent before its limits are checked, by parse and render
    alike, and the value parsed is the value sent."""
    assert accepts(scope_cat, value) == (accepted, accepted)
    if accepted:
        sent = render(scope_cat.entry("horizontal.scale").set, {"seconds": value})
        assert sent == f"HORIZONTAL:SCALE {format(value, '.6E')}"
        parsed = parse(scope_cat, f"HOR:SCA {value!r}").args["seconds"]
        assert parsed == float(sent.split(" ")[1])
        assert render(scope_cat.entry("horizontal.scale").set, {"seconds": parsed}) == (
            sent
        )


def test_nr3_parse_and_render_agree_near_the_limits():
    """Over values a few parts in 10^8 either side of each limit, including a
    limit with more digits than are sent."""
    for cat, limits in [
        (with_scale(), (1e-9, 1000.0)),
        (with_scale(max=1.23456789), (1.23456789,)),
    ]:
        for limit in limits:
            outcomes = set()
            for step in range(-120, 121):
                value = limit * (1 + step * 1e-8)
                render_ok, parse_ok = accepts(cat, value)
                assert render_ok == parse_ok, (limit, value)
                outcomes.add(render_ok)
            assert outcomes == {True, False}, limit  # both sides of the limit


def test_nr3_limit_messages_tell_the_value_from_the_limit():
    """Fix round 1: the value is shown as it is sent, and the limit in full, so
    they never read the same."""
    cat = with_scale(max=1.23456789)
    reason = refused(cat, "HOR:SCA 1.23456789").reason
    assert reason == "seconds: 1.234568E+00 s is above the maximum, 1.23456789 s"
    with pytest.raises(CommandRefused) as e:
        render(cat.entry("horizontal.scale").set, {"seconds": 1.23456789})
    assert e.value.reason == reason
    assert refused(with_scale(), "HOR:SCA 1000.0006").reason == (
        "seconds: 1.000001E+03 s is above the maximum, 1.000000E+03 s"
    )
    assert refused(with_scale(), "HOR:SCA 9.999994e-10").reason == (
        "seconds: 9.999994E-10 s is below the minimum, 1.000000E-09 s"
    )


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("HORIZONTAL:SCALE 4E-9", 4e-9),
        ("hor:sca 4e-9", 4e-9),
        ("HOR:SCA 2.000000E-02", 0.02),
        ("HOR:SCA +1E+1", 10.0),
        ("HOR:SCA 1.E2", 100.0),
        ("HOR:SCA .5e-3", 0.0005),
        ("HOR:SCA 5.", 5.0),
        ("HOR:SCA 7", 7.0),
        # Rounded to the seven digits sent; six decimals would make it 0.
        ("HOR:SCA 4.0000004E-9", 4e-9),
        ("HOR:SCA 1.23456789E-6", 1.234568e-6),
    ],
)
def test_nr3_argument_parses_exponents(scope_cat, text, seconds):
    assert parse(scope_cat, text).args == {"seconds": seconds}


@pytest.mark.parametrize(
    "text",
    [
        *("HOR:SCA MAX", "HOR:SCA DEF", "HOR:SCA 4ns", "HOR:SCA 4E", "HOR:SCA E-9"),
        *("HOR:SCA 4E-9.5", "HOR:SCA 4 E-9", "HOR:SCA 4E 9", "HOR:SCA 0x5"),
        *("HOR:SCA nan", "HOR:SCA inf", "HOR:SCA 1E400", "HOR:SCA ."),
        *("HOR:SCA 1E-400", "HOR:SCA -4E-9", "HOR:SCA 1.000001E3", "HOR:SCA 4D-9"),
        "HOR:SCA 1E" + "9" * 5000,
    ],
)
def test_nr3_argument_refused(scope_cat, text):
    assert refused(scope_cat, text).reason.startswith("seconds: ")


@pytest.mark.parametrize("text", ["VOLT 5E0", "VOLT MAX", "VOLT 5V", "VOLT 5e-1"])
def test_safety_number_still_refuses_exponents(scope_cat, text):
    """A catalog with NR3 arguments still takes only plain decimals for safety ones."""
    reason = refused(scope_cat, text).reason
    assert reason.startswith("volts: ") and "plain decimal number" in reason


def test_safety_number_stays_plain_decimal_if_the_model_is_bypassed(cat):
    """A safety argument can't be nr3 when a catalog loads; marked so afterwards
    (assignment isn't validated), it still takes and sends only plain decimals."""
    bypassed = cat.model_copy(deep=True)
    form = bypassed.entry("source.voltage").set
    form.args[0].nr3 = True
    assert render(form, {"volts": 5.0}) == "VOLTAGE 5"
    assert render(form, {"volts": 12.3456789}) == "VOLTAGE 12.345679"
    assert "plain decimal number" in refused(bypassed, "VOLT 5E0").reason
    assert parse(bypassed, "VOLT 30.0000004").args == {"volts": 30.0}  # quantized


def test_mixed_case_wire_loads_and_renders_as_written():
    """Tek writes a mnemonic's short form in capitals, and the catalog keeps the
    spelling the bench was sent; it is checked against the long form in any case."""
    entry = {
        "id": "horizontal.record",
        "header": "HORizontal:RECOrdlength",
        "page": "2-169",
        "group": "Horizontal",
        "description": "Sets or queries the record length, in points.",
        "pattern": "HORizontal:RECOrdlength",
        "set": {
            "wire": "HORizontal:RECOrdlength",
            "effect": "CONFIGURE",
            "args": [{"name": "points", "type": "enum", "values": ["100000"]}],
        },
        "query": {
            "wire": "HORizontal:RECOrdlength?",
            "effect": "PASSIVE",
            "reply": "line",
        },
    }
    data = mini_data()
    data["entries"].append(entry)
    cat = Catalog.model_validate(data)
    record = cat.entry("horizontal.record")
    p = parse(cat, "HOR:RECO?")
    assert (p.entry, p.form) == (record, record.query)
    assert render(p.form, p.args) == "HORizontal:RECOrdlength?"
    p = parse(cat, "horizontal:recordlength 100000")
    assert render(p.form, p.args) == "HORizontal:RECOrdlength 100000"


@pytest.mark.parametrize(
    "wire", ["Voltage", "VOLTage", "voltage", "SOURce:VOLTage:LEVel", ":VOLTage"]
)
def test_wires_may_use_any_case_of_the_long_form(tmp_path, wire):
    cat = load_changed(tmp_path, setting("source.voltage", "set.wire", wire))
    form = cat.entry("source.voltage").set
    assert render(form, {"volts": 5.0}) == f"{wire} 5"
    assert parse(cat, f"{wire} 5").form is form


@pytest.mark.parametrize(
    "wire",
    [
        "STATUS:OPERATION:INSTRUMENT:Enable?",
        ":STATUS:OPERATION:INSTRUMENT:ENABLE?",
    ],
)
def test_wires_that_differ_only_in_case_or_the_leading_colon_are_the_same(
    tmp_path, wire
):
    change = setting("status.operation.instrument.event", "query.wire", wire)
    with pytest.raises(ConfigError, match="same query wire"):
        load_changed(tmp_path, change)


_VOLTS = {"name": "volts", "type": "number", "unit": "V", "min": 0, "max": 31}
_VOLTS |= {"safety": True, "decimals": 2}
_TOLD = {"page": "1", "group": "Output", "description": "A test entry."}
# VSET1:5.00 has its number right after the colon, and OUT1's last digit is an infix.
GLUED = {
    "model": "glued",
    "dialect": "scpi",
    "entries": [
        _TOLD
        | {"id": "volts", "header": "VSET<X>:<NR2>", "pattern": "VSET<x>"}
        | {"infixes": {"x": [1, 1]}}
        | {"set": {"wire": "VSET{x}:", "effect": "CONFIGURE", "args": [_VOLTS]}}
        | {"query": {"wire": "VSET{x}?", "effect": "PASSIVE", "reply": "count"}},
        _TOLD
        | {"id": "output", "header": "OUT<Boolean>", "pattern": "OUT<on>"}
        | {"infixes": {"on": [0, 1]}}
        | {"set": {"wire": "OUT{on}", "effect": "CONFIGURE"}},
    ],
}


@pytest.mark.parametrize(
    "text,args",
    [
        *((f"VSET1:{v:.2f}", {"x": 1, "volts": v}) for v in (5, 20.5, 0.07, -0.0, 31)),
        *(("VSET1?", {"x": 1}), ("OUT1", {"on": 1}), ("OUT0", {"on": 0})),
        # Refused, also what means the same
        *((f"VSET1:{v}", None) for v in ("5", "5.0", "5.000", "05.00", "+5.00")),
        *((f"VSET1:{v}", None) for v in (" 5.00", "", "5.00,1", "5.00?", "31.01")),
        *((text, None) for text in ("VSET1 5.00", "VSET1 :5.00", "VSET1::5.00")),
        *((text, None) for text in ("VSET1", "vset1:5.00", "VSET01:5.00")),
        *((text, None) for text in ("VSET2:5.00", "VSET:5.00", "OUT1:5.00")),
        *((text, None) for text in ("OUT 1", "OUT2")),
    ],
)
def test_a_value_glued_to_its_command(text, args):
    """What's typed stands for these arguments and is what they're sent as, or it's
    refused. A number with more decimals isn't rounded."""
    cat = Catalog.model_validate(GLUED)
    if args is None:
        refused(cat, text)
        return
    text = text.replace("-", "")  # a negative zero is sent as zero
    parsed = parse(cat, text)
    assert parsed.args == args and render(parsed.form, args) == text
    if parsed.form.glued:
        with pytest.raises(CommandRefused, match="over 2 decimals"):
            render(parsed.form, args | {"volts": args["volts"] + 0.005})


def _setting(name, word, arg, end=":"):
    """A setting of a channel, whose name is the second word."""
    head = {"id": f"channel.{name}", "header": "CH1", "pattern": f"CH<x> {word}"}
    form = {"wire": f"CH{{x}} {word}{end}", "effect": "CONFIGURE", "args": [arg]}
    form["manual_by_profile"] = {"scope": [f"CH{x} {word}{end}" for x in (1, 2)]}
    return _TOLD | head | {"infixes": {"x": [1, 2]}, "set": form}


SECOND_WORDS = {
    "model": "words",
    "dialect": "scpi",
    "guide": "The manual",
    "queries_require_verification": True,
    "entries": [
        _setting("scale", "VOLts", {"name": "volts", "type": "number", "nr3": True}),
        _setting(
            "coupling",
            "COUpling",
            {"name": "to", "type": "enum", "values": ["AC", "DC"]},
        ),
        _setting(
            "load", "LOAD", {"name": "ohms", "type": "number", "words": ["HZ"]}, ","
        ),
        _setting(
            "rise",
            "RISE",
            {"name": "s", "type": "number", "min": 1e-9, "max": 1e6, "places": 10},
            ",",
        ),
        _TOLD
        | {"id": "channel", "header": "CH1", "pattern": "CH<x>"}
        | {"infixes": {"x": [1, 2]}}
        | {
            "query": {
                "wire": "CH{x}?",
                "effect": "PASSIVE",
                "reply": "line",
                "args": [
                    {
                        "name": "only",
                        "type": "enum",
                        "values": ["PRObe"],
                        "optional": True,
                    }
                ],
                "manual_by_profile": {"scope": ["CH1?", "CH1? PROBE", "CH2?"]},
            }
        },
    ],
}


@pytest.mark.parametrize(
    "text,sent",
    [
        ("CH1 VOLts:0.1", "CH1 VOLts:1.000000E-01"),
        ("ch2 vol:5E-3", "CH2 VOLts:5.000000E-03"),
        ("CH1 COU:dc", "CH1 COUpling:DC"),
        ("CH1?", "CH1?"),
        ("CH1? probe", "CH1? PROBE"),
        ("ch1 load,50", "CH1 LOAD,50"),
        ("CH2 LOAD,hz", "CH2 LOAD,HZ"),
        ("CH1 RISE,0.0000000084", "CH1 RISE,0.0000000084"),
        ("CH1 RISE,22.4", "CH1 RISE,22.4"),
        ("CH1 RISE,1000000", "CH1 RISE,1000000"),
        # No other separator, no second setting, and nothing beside the value
        *((text, None) for text in ("CH1 LOAD,50,RISE,1", "CH1 LOAD:50", "CH1 LOAD,")),
        *((text, None) for text in ("CH1 VOLts,0.1", "CH1 LOAD 50", "CH1 LOAD,HZ,50")),
        *((text, None) for text in ("CH1 RISE,8.4e-09", "CH1 RISE,0.0000000008")),
        *((text, None) for text in ("CH1:VOLts:0.1", "CH1 VOLts 0.1", "CH1 VOLts:")),
        *((text, None) for text in ("CH1 VOLts:0.1,COUpling:DC", "CH1 VOLts:DC")),
        *((text, None) for text in ("CH1", "CH1 VOLts?", "CH3 VOLts:1", "CH1 FOO:1")),
    ],
)
def test_a_setting_named_by_the_second_word(text, sent):
    """Each has its own entry and page, though they share the first word."""
    cat = Catalog.model_validate(SECOND_WORDS)
    if sent is None:
        refused(cat, text)
        return
    parsed = parse(cat, text)
    assert render(parsed.form, parsed.args) == sent
    assert cat.unverified(parsed.form, sent, "scope", manual=True) is None
