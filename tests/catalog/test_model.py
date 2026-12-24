"""The catalog model's rules for arguments (Plan 2, Task 1): which numbers may be
written in NR3, and how enumerated values may be spelt; and for forms (Task 2): a set
form that answers, and a raw form that sends a checked learn string as it is."""

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from beamfind.catalog.model import Argument, Catalog, is_request
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.instruments.loader import load_drivers

MINI = Path(__file__).with_name("mini.json")


def test_nr3_is_off_by_default():
    assert Argument(name="v", type="number").nr3 is False
    assert Argument(name="v", type="number", nr3=True).nr3 is True


def test_nr3_refused_on_safety_arguments():
    with pytest.raises(ValidationError, match="a safety argument takes plain decimal"):
        Argument(name="v", type="number", min=0, max=30, safety=True, nr3=True)


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "int"},
        {"type": "int", "min": 0, "max": 5, "safety": True},
        {"type": "bool"},
        {"type": "enum", "values": ["ON", "OFF"]},
        {"type": "channel", "values": ["CH1"]},
        {"type": "string", "max_len": 8},
    ],
)
def test_nr3_only_on_numbers(fields):
    with pytest.raises(ValidationError, match="nr3 is only for number arguments"):
        Argument(name="a", nr3=True, **fields)


def catalog_with(values: list[str]) -> Catalog:
    """mini.json and a set whose one argument is an enum of ``values``."""
    data = json.loads(MINI.read_text(encoding="utf-8"))
    data["entries"].append(
        {
            "id": "data.composition",
            "header": "DATa:COMPosition",
            "page": "2-126",
            "group": "Waveform Transfer",
            "description": "Sets which waveform data a transfer sends.",
            "pattern": "DATa:COMPosition",
            "set": {
                "wire": "DATA:COMPOSITION",
                "effect": "CONFIGURE",
                "args": [{"name": "value", "type": "enum", "values": values}],
            },
        }
    )
    return Catalog.model_validate(data)


@pytest.mark.parametrize(
    "values,text,value,wire",
    [
        (
            ["COMPOSITE_YT", "SINGULAR_YT"],
            "DATA:COMP composite_yt",
            "COMPOSITE_YT",
            "DATA:COMPOSITION COMPOSITE_YT",
        ),
        (
            ["COMPOSITE_YT", "SINGULAR_YT"],
            "DAT:COMP SINGULAR_YT",
            "SINGULAR_YT",
            "DATA:COMPOSITION SINGULAR_YT",
        ),
        (
            ["100000", "1000000"],
            "DATA:COMP 1000000",
            "1000000",
            "DATA:COMPOSITION 1000000",
        ),
        (["1", "2"], "DATA:COMP 2", "2", "DATA:COMPOSITION 2"),
        # Capitals then lower case still give a short form, before the underscore.
        (["COMPosite_YT", "RUNSTop"], "DATA:COMP comp_yt", "COMPOSITE_YT", None),
        (["CH1", "MATH_2A"], "DATA:COMP math_2a", "MATH_2A", None),
    ],
)
def test_enum_values_take_underscores_and_digits(values, text, value, wire):
    cat = catalog_with(values)
    p = parse(cat, text)
    assert p.args == {"value": value}
    assert render(p.form, p.args) == (wire or f"DATA:COMPOSITION {value}")


@pytest.mark.parametrize(
    "text", ["DATA:COMP 10000", "DATA:COMP 01000000", "DATA:COMP 1e6", "DATA:COMP 1_0"]
)
def test_digit_values_match_exactly(text):
    with pytest.raises(CommandRefused, match="isn't one of"):
        parse(catalog_with(["100000", "1000000"]), text)


@pytest.mark.parametrize(
    "value",
    [
        *("on", "_YT", "YT_", "COMPOSITE__YT", "COMPOSITE_yt", "COMPOSITE-YT"),
        *("1A", "1_000", "-1", "+1", "1.5", "", " 1", "COMPOSITE_YT ", "Ab_"),
    ],
)
def test_malformed_values_refused(value):
    with pytest.raises(ValidationError, match="isn't a value"):
        Argument(name="m", type="enum", values=[value])


def test_values_that_share_a_form_refused():
    with pytest.raises(ValidationError, match="share the form COMP_YT"):
        Argument(name="m", type="enum", values=["COMPosite_YT", "COMP_YT"])


def test_nr3_is_written_out_only_when_set():
    """Plan 2 Task 1's review (Sol): an argument without nr3 serializes as it did
    before nr3 existed, so the 2230's search results keep their size."""
    plain = Argument(name="v", type="number", min=0, max=5)
    assert "nr3" not in plain.model_dump() and "nr3" not in plain.model_dump_json()
    marked = Argument(name="v", type="number", nr3=True)
    assert marked.model_dump()["nr3"] is True
    for arg in (plain, marked):
        assert Argument.model_validate_json(arg.model_dump_json()) == arg


# Forms that answer, and raw forms (Task 2)

# A learn string as the scope's SET? gives it, quotes and semicolons included.
LEARN = '*RST;:ACQ:STATE 0;:CH1:LAB "a;b"'
TEXT_ARG = {"name": "text", "type": "string", "max_len": 65536}


def request_entry(*, drop: tuple[str, ...] = (), **changes: object) -> dict:
    """HARDCopy START: a set form that answers with a screen image, its fixed word an
    enum argument; without the keys in ``drop`` and with ``changes``."""
    form = {
        "wire": "HARDCOPY",
        "effect": "CONFIGURE",
        "args": [{"name": "value", "type": "enum", "values": ["STARt"]}],
        "reply": "binary",
        "max_bytes": 1048576,
        "deadline_s": 10.0,
        "internal": "scope_screenshot reads the screen",
        "verified_on_bench": "test",
    } | changes
    for key in drop:
        del form[key]
    return {
        "id": "image.capture",
        "header": "HARDCopy",
        "page": "test",
        "group": "Hard Copy",
        "description": "A test form: starts a screen image and answers with it.",
        "pattern": "HARDCopy",
        "set": form,
    }


def raw_entry(
    *, kind: str = "set", drop: tuple[str, ...] = (), **changes: object
) -> dict:
    """A raw form that sends a learn string as it is, as the ``kind`` form of a test
    entry; without the keys in ``drop`` and with ``changes``."""
    form = {
        "wire": "SETUP:RESTORE" + ("?" if kind == "query" else ""),
        "effect": "CONFIGURE",
        "raw": True,
        "args": [TEXT_ARG],
        "internal": "scope_setup_restore sends a checked learn string",
    } | changes
    if kind == "query":
        form.setdefault("reply", "line")
    for key in drop:
        del form[key]
    return {
        "id": "setup.restore",
        "header": "SETUp:RESTore",
        "page": "test",
        "group": "Save and Recall",
        "description": "A test form: sends a saved learn string back as it is.",
        "pattern": "SETUp:RESTore",
        kind: form,
    }


def catalog_of(*entries: dict, **top: object) -> Catalog:
    """mini.json with ``entries`` added and ``top`` changes to its top level."""
    data = json.loads(MINI.read_text(encoding="utf-8"))
    data["entries"] += list(entries)
    data |= top
    return Catalog.model_validate(data)


@pytest.mark.parametrize("reply", ["line", "block", "binary"])
def test_request_form_must_be_internal_and_verified(reply):
    """A set form with a data reply is a request: only the driver sends it, and where
    the catalog sends only verified queries, it must be verified too."""
    with pytest.raises(
        ValidationError, match=rf"answers \({reply}\), so it must be internal"
    ):
        catalog_of(request_entry(drop=("internal",), reply=reply))
    unverified = request_entry(drop=("verified_on_bench",), reply=reply)
    with pytest.raises(ValidationError, match="give it verified_on_bench"):
        catalog_of(unverified, queries_require_verification=True)
    # Without the requirement it loads unverified, as a query does.
    assert catalog_of(unverified).entry("image.capture").set.verified_on_bench is None
    loaded = catalog_of(request_entry(reply=reply), queries_require_verification=True)
    form = loaded.entry("image.capture").set
    assert is_request("set", form)
    assert render(form, {"value": "START"}) == "HARDCOPY START"


def query_entry(**changes: object) -> dict:
    """A verified line query, with ``changes`` to its form."""
    form = {
        "wire": "SLOW:READING?",
        "effect": "PASSIVE",
        "reply": "line",
        "verified_on_bench": "test",
    } | changes
    return {
        "id": "slow.reading",
        "header": "SLOW:READing?",
        "page": "test",
        "group": "Measurement",
        "description": "A test form: a reading.",
        "pattern": "SLOW:READing",
        "query": form,
    }


@pytest.mark.parametrize("record", ["", "   ", "\t"])
def test_a_blank_bench_record_is_refused(record):
    """A bench record names the run that verified a form's exact text: a blank one
    is a mistake, whatever the form, and would read as verified (fix round 1)."""
    for entry in (request_entry(verified_on_bench=record), query_entry()):
        entry.get("set", entry.get("query"))["verified_on_bench"] = record
        with pytest.raises(ValidationError, match="a bench record can't be blank"):
            catalog_of(entry)


def test_unverified_says_why_a_form_isnt_sent():
    """Catalog.unverified, which the worker and the direct tools both ask: None for a
    verified form or a catalog that doesn't require it; otherwise why, also for a
    record left blank after loading (fix round 1)."""
    cat = catalog_of(request_entry(), query_entry(), queries_require_verification=True)
    image = cat.entry("image.capture").set
    reading = cat.entry("slow.reading").query
    assert cat.unverified(image) is None and cat.unverified(reading) is None
    reading.verified_on_bench = None
    image.verified_on_bench = "  "
    assert cat.unverified(reading) == (
        "SLOW:READING? isn't verified on the bench, and mini's catalog sends only"
        " verified queries and forms that answer"
    )
    assert cat.unverified(image) == (
        "HARDCOPY isn't verified on the bench, and mini's catalog sends only"
        " verified queries and forms that answer"
    )
    relaxed = catalog_of(query_entry(verified_on_bench=None))
    assert relaxed.unverified(relaxed.entry("slow.reading").query) is None


@pytest.mark.parametrize("effect", ["ENERGIZE", "DESTRUCTIVE"])
def test_request_form_never_energizes(effect):
    """A request isn't counted as the caller's write, so it can't be one that needs
    the user's approval."""
    with pytest.raises(ValidationError, match=f"answers, so it can't be {effect}"):
        catalog_of(request_entry(effect=effect))


def test_only_a_set_form_with_a_data_reply_is_a_request():
    cat = catalog_of(request_entry(), raw_entry())
    assert not is_request("set", cat.entry("source.voltage").set)  # no reply
    assert not is_request("query", cat.entry("source.voltage").query)  # a query
    assert not is_request("set", cat.entry("setup.restore").set)  # raw, no reply
    assert is_request("set", cat.entry("image.capture").set)


def test_raw_form_shape():
    form = catalog_of(raw_entry()).entry("setup.restore").set
    assert form.raw
    assert render(form, {"text": LEARN}) == LEARN  # verbatim: no quotes, no wire


@pytest.mark.parametrize(
    "entry,message",
    [
        (
            raw_entry(
                args=[TEXT_ARG, {"name": "more", "type": "string", "max_len": 8}]
            ),
            "exactly one argument",
        ),
        (raw_entry(args=[]), "exactly one argument"),
        (raw_entry(args=[{"name": "text", "type": "int"}]), "exactly one argument"),
        (
            raw_entry(args=[{"name": "body", "type": "string", "max_len": 8}]),
            "exactly one argument",
        ),
        (raw_entry(args=[TEXT_ARG | {"optional": True}]), "exactly one argument"),
        (raw_entry(effect="PASSIVE"), "a raw form is CONFIGURE, not PASSIVE"),
        (raw_entry(effect="ENERGIZE"), "a raw form is CONFIGURE, not ENERGIZE"),
        (raw_entry(drop=("internal",)), "a raw form must be internal"),
        (raw_entry(reply="binary"), "a raw form answers nothing"),
        (raw_entry(reply="prompt"), "a raw form answers nothing"),
        # A query needs a reply kind, and a raw form answers nothing.
        (raw_entry(kind="query"), "a raw form answers nothing"),
        (raw_entry(kind="query", reply="none"), "the query needs a reply kind"),
    ],
)
def test_raw_form_shape_refused(entry, message):
    with pytest.raises(ValidationError, match=message):
        catalog_of(entry)


def test_raw_form_entry_has_no_infixes():
    entry = raw_entry(wire="SETUP{x}:RESTORE") | {
        "pattern": "SETUp<x>:RESTore",
        "infixes": {"x": [1, 2]},
    }
    with pytest.raises(ValidationError, match="a raw form's entry can't have infixes"):
        catalog_of(entry)


@pytest.mark.parametrize(
    "text",
    ["*RST\n", "*RST\n:ACQ:STATE 0", "*RST\r", "*RST\t", ':CH1:LAB "\x7f"', "é"],
)
def test_raw_text_must_be_printable_ascii(text):
    """No LF, CR or other control character, and nothing above 0x7E: the text is
    one message, and the transport adds its LF."""
    form = catalog_of(raw_entry()).entry("setup.restore").set
    with pytest.raises(CommandRefused, match="printable ASCII"):
        render(form, {"text": text})


@pytest.mark.parametrize(
    "text",
    ["*RST;*IDN?", "SET?", ':CH1:LAB "a";*IDN?', "*RST;:ACQ:STATE?", "?", "*IDN ?"],
)
def test_raw_text_holds_no_query(text):
    """A query inside a learn string would leave a reply nobody reads (the hazard
    that hung the scope on the bench) and an *IDN? the driver never observes: a '?'
    outside double quotes is refused (fix round 1)."""
    form = catalog_of(raw_entry()).entry("setup.restore").set
    with pytest.raises(CommandRefused, match="can't hold a query"):
        render(form, {"text": text})


@pytest.mark.parametrize(
    "text",
    [':CH1:LAB "what?"', ':CH1:LAB "say ""hi?"" now"', ':CH1:LAB "a?";:CH2:LAB "?"'],
)
def test_raw_text_may_quote_a_question_mark(text):
    """A label in double quotes may hold '?', its quotes doubled or not."""
    form = catalog_of(raw_entry()).entry("setup.restore").set
    assert render(form, {"text": text}) == text


@pytest.mark.parametrize("text", [':CH1:LAB "a?', ':CH1:LAB "a', ':CH1:LAB "a""'])
def test_raw_text_ends_its_quotes(text):
    """Text that ends inside a quoted string is refused: what follows its open
    quote can't be told apart from a label."""
    form = catalog_of(raw_entry()).entry("setup.restore").set
    with pytest.raises(CommandRefused, match="ends inside a quoted string"):
        render(form, {"text": text})


def test_raw_text_checks():
    form = (
        catalog_of(raw_entry(args=[TEXT_ARG | {"max_len": 8}]))
        .entry("setup.restore")
        .set
    )
    assert render(form, {"text": "*RST;*CL"}) == "*RST;*CL"  # exactly max_len
    with pytest.raises(CommandRefused, match="9 characters; at most 8"):
        render(form, {"text": "*RST;*CLS"})
    for blank in ("", "   "):
        with pytest.raises(CommandRefused, match="the text is empty"):
            render(form, {"text": blank})
    with pytest.raises(TypeError, match="text is string"):
        render(form, {"text": b"*RST"})
    with pytest.raises(ValueError, match="takes text alone"):
        render(form, {})
    with pytest.raises(ValueError, match="takes text alone"):
        render(form, {"text": "*RST", "value": "x"})


def test_a_refused_raw_form_renders_nothing():
    form = (
        catalog_of(raw_entry(refused="not on this firmware")).entry("setup.restore").set
    )
    with pytest.raises(CommandRefused, match="not on this firmware"):
        render(form, {"text": "*RST"})


def test_prompt_set_form_loads_as_an_ordinary_set():
    """A set form whose reply is the meter's prompt isn't a request: it needs neither
    internal nor verification, even where the catalog requires verified queries."""
    entry = {
        "id": "meter.range",
        "header": "RANGE",
        "page": "test",
        "group": "Measurement",
        "description": "A test form: a meter set command answered by its prompt.",
        "pattern": "RANGe",
        "set": {
            "wire": "RANGE",
            "effect": "CONFIGURE",
            "reply": "prompt",
            "args": [{"name": "value", "type": "int", "min": 1, "max": 7}],
        },
    }
    form = catalog_of(entry, queries_require_verification=True).entry("meter.range").set
    assert not is_request("set", form)
    assert form.internal is None and form.verified_on_bench is None


def per_profile_entry(id: str, pattern: str, wire: str, records: dict) -> dict:
    """A query verified per profile: ``records`` is its verified_by_profile."""
    return {
        "id": id,
        "header": wire,
        "page": "test",
        "group": "Measurement",
        "description": "A test form: a meter query verified per profile.",
        "pattern": pattern,
        "infixes": {"n": [1, 2]} if "<n>" in pattern else {},
        "query": {
            "wire": wire,
            "effect": "PASSIVE",
            "reply": "prompt",
            "verified_by_profile": records,
        },
    }


RANGE_RECORDS = {
    "a": {"RANGE1?": "run 1", "RANGE2?": "run 1"},
    "b": {"RANGE1?": "run 2"},
}


def test_verification_per_profile_names_exact_rendered_texts():
    """A form verified per profile lists, for each profile, the exact texts it
    renders that the bench verified there, and nothing else verifies it: not a
    plain record beside them, not a catalog that doesn't check verification, and
    not a text in another case or that its wire can't render."""
    ranges = per_profile_entry("range.reading", "RANGE<n>", "RANGE{n}?", RANGE_RECORDS)
    cat = catalog_of(ranges, queries_require_verification=True)
    form = cat.entry("range.reading").query
    assert cat.unverified(form, "RANGE2?", "a") is None
    assert cat.unverified(form, "RANGE1?", "b") is None
    assert cat.unverified(form, "RANGE2?", "b") == (
        "RANGE2? isn't verified on the bench for the b profile, and mini's catalog"
        " sends only verified queries and forms that answer"
    )
    assert "profile isn't known" in cat.unverified(form, "RANGE1?")
    assert cat.unverified(form, "RANGE2?", any_profile=True) is None
    assert cat.unverified(form, None, "b") is None  # some text is verified on b
    # A form without records serializes as it did before they existed.
    assert "verified_by_profile" not in cat.entry("source.voltage").set.model_dump()
    for bad, message in (
        ({"a": {"range1?": "run"}}, "isn't a rendering of RANGE{n}?"),
        ({"a": {"RANGE?": "run"}}, "isn't a rendering of RANGE{n}?"),
        ({"A": {"RANGE1?": "run"}}, "isn't a profile name"),
        ({"a": {"RANGE1?": " "}}, "a bench record can't be blank"),
    ):
        entry = per_profile_entry("range.reading", "RANGE<n>", "RANGE{n}?", bad)
        with pytest.raises(ValidationError, match=re.escape(message)):
            catalog_of(entry, queries_require_verification=True)
    both = per_profile_entry("range.reading", "RANGE<n>", "RANGE{n}?", RANGE_RECORDS)
    both["query"]["verified_on_bench"] = "run 1"
    with pytest.raises(ValidationError, match="not both"):
        catalog_of(both, queries_require_verification=True)
    with pytest.raises(ValidationError, match="set queries_require_verification"):
        catalog_of(ranges)


def cited(entry: dict, **changes: object) -> dict:
    """``entry`` with ``changes`` to its form, in place of any bench record."""
    [form] = [entry[kind] for kind in ("set", "query") if kind in entry]
    form.pop("verified_on_bench", None)
    form |= changes
    return entry


def test_a_manuals_page_counts_only_where_its_asked_for():
    """A citation names a query's exact text or a set's header, on one profile. It counts
    only for a model that nobody has confirmed (``manual``). There, a record that names no
    profile was made on another model and doesn't."""
    from tools.coverage import form_status

    ranges = per_profile_entry("range.reading", "RANGE<n>", "RANGE{n}?", {})
    pages = {"a": {"RANGE1?": "Acme PG p. 7"}, "b": {"RANGE2?": "Acme PG p. 8"}}
    cat = catalog_of(
        cited(ranges, verified_by_profile={}, manual_by_profile=pages),
        cited(request_entry(), manual_by_profile={"a": {"HARDCOPY": "Acme PG p. 9"}}),
        cited(query_entry(), verified_on_bench="on another model"),
        queries_require_verification=True,
    )
    ranged = cat.entry("range.reading").query
    image, plain = cat.entry("image.capture").set, cat.entry("slow.reading").query
    assert cat.unverified(ranged, "RANGE1?", "a", manual=True) is None
    assert cat.unverified(image, "HARDCOPY START", "a", manual=True) is None
    for form, text, profile in (
        (ranged, "RANGE2?", "a"),
        (image, "HARDCOPY START", "b"),
        (plain, "SLOW:READING?", "a"),
    ):
        why = cat.unverified(form, text, profile, manual=True)
        assert why and why.startswith(f"{text} has no manual page or bench record")
    # Any other model keeps to the bench. Before the profile is known either will do.
    assert "isn't verified" in cat.unverified(ranged, "RANGE1?", "a", any_profile=True)
    assert "isn't verified" in cat.unverified(image, "HARDCOPY START", "a")
    for form in (ranged, plain):
        assert cat.unverified(form, any_profile=True, manual=True) is None
    assert cat.backing(ranged, "RANGE1?", "a") == "manual, Acme PG p. 7"
    assert form_status(cat, cat.entry("range.reading"), "query") == (
        "unverified; from the manual on a: RANGE1? (Acme PG p. 7); b: RANGE2? (Acme PG"
        " p. 8)"
    )
    # A wire's leading colon goes out with it, so a citation has it too.
    colon = per_profile_entry("range.reading", "RANGE<n>", ":RANGE{n}?", {})
    pages = {"a": {":RANGE1?": "Acme PG p. 7"}}
    cat = catalog_of(
        cited(colon, manual_by_profile=pages), queries_require_verification=True
    )
    ranged = cat.entry("range.reading").query
    assert cat.unverified(ranged, ":RANGE1?", "a", manual=True) is None
    for entry, text, page, message in (
        (
            colon,
            "RANGE1?",
            "Acme PG p. 7",
            "cited text 'RANGE1?' isn't a rendering of :RANGE{n}?",
        ),
        (
            request_entry(),
            "HARDCOPY START",
            "Acme PG p. 9",
            "what comes before its arguments, 'HARDCOPY'",
        ),
        (
            request_entry(),
            "HARDCOP",
            "Acme PG p. 9",
            "cited text 'HARDCOP' isn't a rendering",
        ),
        (request_entry(), "HARDCOPY", "Acme PG", "'Acme PG' isn't a citation"),
    ):
        entry = cited(entry, manual_by_profile={"a": {text: page}})
        with pytest.raises(ValidationError, match=re.escape(message)):
            catalog_of(entry, queries_require_verification=True)


def test_coverage_lists_verification_per_profile():
    """The coverage matrix shows, for a query verified per profile, each profile's
    verified texts, and calls one verified on no profile unverified, as the meter's
    COMP? will be (EXPECTED_UNVERIFIED)."""
    from tools.coverage import coverage

    cat = catalog_of(
        per_profile_entry("range.reading", "RANGE<n>", "RANGE{n}?", RANGE_RECORDS),
        per_profile_entry("compare", "COMP", "COMP?", {"a": {}, "b": {}}),
        queries_require_verification=True,
    )
    rows = {row.split("`")[1]: row for row in coverage(cat).splitlines()[2:]}
    assert rows["RANGE{n}?"].endswith(
        "| - | executable (PASSIVE; verified on a: RANGE1?, RANGE2?; b: RANGE1?) |"
    )
    assert rows["COMP?"].endswith("| - | unverified |")


def test_catalog_notes_are_optional_and_short():
    """Task 13b's fix round: a catalog may carry notes, which command_search shows
    once with any hit from it. They are optional, never blank, and at most
    CATALOG_NOTES_LIMIT (300) characters, so a family's notes stay a few lines;
    every shipped catalog keeps to it."""
    from beamfind.catalog.model import CATALOG_NOTES_LIMIT, load_catalog

    assert CATALOG_NOTES_LIMIT == 300
    data = json.loads(MINI.read_text())
    assert Catalog.model_validate(data).notes is None
    full = "x" * CATALOG_NOTES_LIMIT
    assert Catalog.model_validate({**data, "notes": full}).notes == full
    with pytest.raises(ValidationError, match="300"):
        Catalog.model_validate({**data, "notes": full + "x"})
    with pytest.raises(ValidationError, match="blank"):
        Catalog.model_validate({**data, "notes": "  "})
    catalogs = Path(__file__).resolve().parents[2] / "catalogs"
    for path in catalogs.glob("*.json"):
        if path.name.endswith((".index.json", ".index-review.json")) or (
            "learn-headers" in path.name
        ):
            continue
        notes = load_catalog(path).notes
        assert notes is None or len(notes) <= CATALOG_NOTES_LIMIT, path.name


# A unit tool's name with a default unit name in front: what a catalog would say if
# it named the example bench's unit instead of writing <unit>_ (Task 13b).
HARD_CODED_UNIT = re.compile(r"\b(?:supply|scope|meter|generator|afg|load)_[a-z]")


def _hard_coded_unit_tools(catalog: Catalog) -> list[str]:
    """Each place a catalog's own text names a unit tool by a default unit name:
    its notes, and each entry's description and reasons."""
    found = []
    texts = [("notes", catalog.notes)]
    for entry in catalog.entries:
        texts += [
            (f"{entry.id} description", entry.description),
            (f"{entry.id} refused", entry.refused),
        ]
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None:
                continue
            texts += [
                (f"{entry.id} {kind} refused", form.refused),
                (f"{entry.id} {kind} internal", form.internal),
                *(
                    (f"{entry.id} {kind} refuse_when {key}", reason)
                    for key, reason in form.refuse_when.items()
                ),
            ]
    for where, text in texts:
        if text is not None and HARD_CODED_UNIT.search(text):
            found.append(f"{where}: {text}")
    return found


def test_no_catalog_names_a_unit_tool_by_a_default_unit_name():
    """Task 13b's fix round 3: a catalog names a unit's tool as <unit>_..., which
    the tools show with the unit's own name; a later family's catalog that names
    meter_read or generator_output_on would be wrong on any other unit name."""
    from beamfind.catalog.model import load_catalog

    data = json.loads(MINI.read_text())
    data["notes"] = "read it with meter_read"
    data["entries"][0]["description"] = "see generator_status"
    found = _hard_coded_unit_tools(Catalog.model_validate(data))
    assert "notes: read it with meter_read" in found
    assert "source.voltage description: see generator_status" in found
    for name in ("afg_status", "load_status"):
        data["notes"] = f"read it with {name}"
        assert f"notes: read it with {name}" in _hard_coded_unit_tools(
            Catalog.model_validate(data)
        )
    catalogs = Path(__file__).resolve().parents[2] / "catalogs"
    checked = 0
    for path in sorted(catalogs.glob("*.json")):
        if path.name.endswith((".index.json", ".index-review.json")) or (
            "learn-headers" in path.name
        ):
            continue
        assert _hard_coded_unit_tools(load_catalog(path)) == [], path.name
        checked += 1
    assert checked >= 2


# The queries a shipped catalog leaves unverified on purpose, by model and header:
# the meter's COMP? (its entry's header is COMP, with the set form), which the bench
# hasn't verified on either profile (test_coverage_lists_verification_per_profile).
EXPECTED_UNVERIFIED: dict[str, set[str]] = {
    "fluke45": {"COMP"},
}


@pytest.mark.parametrize(
    "driver", load_drivers(None).values(), ids=lambda driver: driver.model
)
def test_coverage_lists_every_entry_once(driver, capsys):
    from beamfind.catalog.model import load_catalog
    from tools.coverage import main

    path = driver.catalog_path()
    cat = load_catalog(path)
    assert main([str(path)]) == 0
    rows = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("| `")
    ]
    assert sorted(row.split("`")[1] for row in rows) == sorted(
        e.header for e in cat.entries
    )
    unverified = {row.split("`")[1] for row in rows if "unverified" in row}
    assert unverified == EXPECTED_UNVERIFIED.get(cat.model, set())
