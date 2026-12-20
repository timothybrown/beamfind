"""Tests for the Tek family's learn-string parser.

``learn_check`` is tested on its own, with strings in the bench's spellings
(``docs/Instruments.md``, 2026-12-13: short-form compound headers, ``:LOC NON``,
``:ACQ:STOPA RUNST;STATE 1`` for a setup saved while running).
"""

import re
from pathlib import Path

import pytest
from scope.conformance import scope_unit

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.sim import tek_mso2000 as sim_module

pytestmark = pytest.mark.anyio

FAMILY = TekMSO2000Family
DRIVER = FAMILY(scope_unit(FAMILY))
# A setup saved while running, in the bench's spellings (Instruments.md 46, 65).
RUNNING = (
    "*RST;:ACQ:STOPA RUNST;STATE 1;MOD SAM;NUME INFI;NUMAV 16;:HEAD 0;:LOC NON"
    ";:ALI 0"
    ';:CH1:SCA 5.0000E-1;POS 0.0E+0;:CH1:LAB "";:HOR:SCA 4.0000E-3'
)


def check(text: str):
    return DRIVER.learn_check(text)


def refused(text: str, *needles: str) -> str:
    """learn_check's refusal of ``text``, which names each of ``needles``."""
    result = check(text)
    assert not result.ok, f"{text!r} passed as {result.body!r}"
    assert result.body is None
    for needle in needles:
        assert needle in result.problem, result.problem
    return result.problem


def body(text: str) -> str:
    result = check(text)
    assert result.ok, result.problem
    return result.body


def units(text: str) -> list[str]:
    return text.split(";")


# --- learn_check ----------------------------------------------------------------


def test_path_rule_resolves_compound_headers():
    # Each relative header continues the previous one's path.
    assert body(RUNNING) == RUNNING.replace("STATE 1", "STATE 0").replace(
        ":LOC NON", ":LOC NONE"
    )
    # A compound relative header: LEV:CH1 after ...:TRIG:A:LEV is ...:TRIG:A:LEV:CH1.
    nested = "*RST;:ACQ:STATE 0;:SEARCH:SEARCH1:TRIG:A:LEV 0.0E+0;LEV:CH1 1.0E+0"
    assert body(nested) == nested
    # ...and a relative header resolved where the rule puts it, not by its name:
    # NUMAV after :HOR:SCA is :HOR:NUMAV, which no SET? holds.
    refused("*RST;:ACQ:STATE 0;:HOR:SCA 4.0E-3;NUMAV 16", "NUMAV", ":HOR:NUMAV")
    # A STATE after a channel's setting is no run state, so it isn't forced: it's
    # :CH1:STATE, which no SET? holds.
    refused("*RST;:ACQ:STATE 0;:CH1:SCA 1.0;STATE 1", ":CH1:STATE")
    # *RST has no path, so nothing can continue it.
    refused("*RST;STATE 0", "STATE")
    # Short and long spellings, in any case, of the headers whose values are
    # pinned; others are matched as the scope's short spelling.
    assert body("*RST;:acq:stopa RUNST;state 1") == "*RST;:acq:stopa RUNST;state 0"


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("*RST;:ACQ:STATE 0;:FOO:BAR 1", ":FOO:BAR"),
        ("*RST;:ACQ:STATE 0;:CH1:SCA 1.0;:HARDCOPY START", ":HARDCOPY"),
        ("*RST;:ACQ:STATE 0;:HARDC START", ":HARDC"),
        ("*RST;:ACQ:STATE 0;:CH1:SCA?", "?"),
        ("*RST;:ACQ:STATE 0;*IDN?", "*IDN?"),
        ("*RST;:ACQ:STATE 0;*CLS", "*CLS"),
        ("*RST;:ACQ:STATE 0;*RST", "*RST"),  # only the first, or it undoes the stop
        ("*RST;:ACQ:STATE 0;:TEKSECURE", ":TEKSECURE"),
        ("*RST;:ACQ:STATE 0;:CH1:SCA 1.0 2.0", ":CH1:SCA"),  # one value, no spaces
        ("*RST;:ACQ:STATE 0;:CH1:SCA :LOCK", ":CH1:SCA"),  # a value is no header
        ("*RST;:ACQ:STATE 0;:CH1:SCA", ":CH1:SCA"),  # every setting has a value
        ('*RST;:ACQ:STATE 0;:CH1:LAB "open', "quote"),
        ("*RST;:ACQ:STATE 0;:CH1:LAB 'open", "quote"),
        ("*RST;:CH1:SCA 1.0", ":ACQ:STATE"),  # no run state to force
        ("", "empty"),
        ("   ", "empty"),
    ],
)
def test_unknown_header_refuses_whole_restore_before_io(text, named):
    refused(text, named)


@pytest.mark.parametrize("label", ["'a\"b'", '"a\'b"', "'\"'", '"\'"'])
def test_both_quote_kinds_hide_nothing(label):
    """A quote of the other kind inside a label neither hides a split nor a ``?``:
    what follows the label is checked as its own header, or the label itself is
    refused (a double quote inside single quotes, which the catalog's own check
    would take for an open string)."""
    for tail, named in (
        (";*IDN?", "*IDN?"),
        (";:HARDCOPY START", ":HARDCOPY"),
        (";:LOCK ALL;:LOC NON", ":LOC"),
    ):
        problem = refused(f"*RST;:ACQ:STATE 0;:CH1:LAB {label}{tail}")
        expected = named if label.startswith('"') else ":CH1:LAB"
        assert expected in problem, problem
    # Quoted the same way, with nothing after it, a double-quoted label passes.
    if label.startswith('"'):
        assert body(f"*RST;:ACQ:STATE 0;:CH1:LAB {label}").endswith(label)


def test_empty_units_are_left_out():
    """Nothing reaches the scope that isn't a header with its value: an empty
    message unit is dropped, not sent."""
    assert (
        body("*RST;;:ACQ:STATE 1; ;:CH1:SCA 1.0;") == "*RST;:ACQ:STATE 0;:CH1:SCA 1.0"
    )


def test_labels_keep_their_text():
    # A semicolon inside a label is the label's; doubled quotes are one quote.
    # A comma inside a label is the label's too.
    for label in ('"a;b"', "'a;b'", '"say ""hi"""', "'it''s'", '""', '"a, b"', "'a,b'"):
        text = f'*RST;:ACQ:STATE 0;:CH1:LAB {label};:CH2:LAB "x"'
        assert body(text) == text
    # A ? the catalog's own check would find outside a double quote, and a single
    # double quote inside single quotes, which would leave it open, are refused
    # here, so whatever passes is sent whole.
    refused("*RST;:ACQ:STATE 0;:CH1:LAB 'why?'", "?", ":CH1:LAB")
    refused("*RST;:ACQ:STATE 0;:CH1:LAB 'a\"b'", ":CH1:LAB")


# The scope writes a label in double quotes (bench 2026-12-13: :CH1:LAB ""), so
# an ordinary learn string can hold :CH1:LAB "Vout?". A ? there is the label's.
QUESTION_LABELS = ['"Vout?"', '"?"', '"say ""hi?"" now"', "\"a'?'b\""]


@pytest.mark.parametrize("label", QUESTION_LABELS)
@pytest.mark.parametrize(
    "header",
    [":CH1:LAB", ":ch1:lab", ":CH1:SCA 1.0;LAB"],
    ids=["short", "lower", "rel"],
)
def test_a_question_mark_inside_double_quotes_is_the_labels(header, label):
    text = f'{RUNNING};{header} {label};:CH2:LAB "x?"'
    assert body(text) == f'{body(RUNNING)};{header} {label};:CH2:LAB "x?"'


@pytest.mark.parametrize(
    ("unit", "named"),
    [
        (":CH1:SCA?", ":CH1:SCA?"),
        (':CH1:LAB? "x"', ":CH1:LAB?"),
        ("*IDN?", "*IDN?"),
        (':CH1:LAB "x"?', ":CH1:LAB"),
        (':CH1:LAB "x",?', ":CH1:LAB"),
        (':CH1:LAB "x?";*IDN?', "*IDN?"),
        (':CH1:LAB "x?";:CH2:SCA?', ":CH2:SCA?"),
        (":CH1:LAB 'why?'", ":CH1:LAB"),
        (":CH1:LAB '?'", ":CH1:LAB"),
    ],
)
def test_a_question_mark_outside_double_quotes_is_refused(unit, named):
    """Outside a double-quoted string a ? asks the scope a question, whatever
    stands before it; the scope never writes single quotes, so a ? inside them
    is refused too."""
    problem = refused(f"{RUNNING};{unit}", named)
    assert "?" in problem, problem


@pytest.mark.parametrize("label", ["'a\"b'", "'1\" tip?'", "'\"?\"'"])
def test_a_double_quote_inside_single_quotes_is_refused(label):
    refused(f"{RUNNING};:CH1:LAB {label}", ":CH1:LAB")


def test_a_quoted_question_mark_leaves_the_pins_as_they_were():
    # Forced whatever it held; and the USB role must still read USBTMC.
    assert body('*RST;:ACQ:STATE "?";:LOC "?"') == "*RST;:ACQ:STATE 0;:LOC NONE"
    refused(f'{RUNNING};:USBD:CONF "?"', ":USBD:CONF", "USBTMC")


@pytest.mark.parametrize(
    ("given", "forced"),
    [
        (":ACQ:STOPA RUNST;STATE 1", ":ACQ:STOPA RUNST;STATE 0"),
        (":ACQ:STATE 1", ":ACQ:STATE 0"),
        (":ACQUIRE:STATE RUN", ":ACQUIRE:STATE 0"),
        (":ACQUIRE:STOPAFTER RUNSTOP;STATE ON", None),  # long STOPA isn't listed
        (":Acq:State 1", ":Acq:State 0"),
        (":ACQ:STATE 0;:LOC ALL", ":ACQ:STATE 0;:LOC NONE"),
        (":ACQ:STATE 0;:LOCK ALL", ":ACQ:STATE 0;:LOCK NONE"),
        (":ACQ:STATE 0;:LOC NON", ":ACQ:STATE 0;:LOC NONE"),
        (":ACQ:STATE 0;:ALI 1", ":ACQ:STATE 0;:ALI 0"),
        (":ACQ:STATE 0;:ALIAS ON", ":ACQ:STATE 0;:ALIAS 0"),
        (":ACQ:STATE 0;:ALIAS:STATE 1", ":ACQ:STATE 0;:ALIAS:STATE 0"),
        (":ACQ:STATE 0;:ALI:STATE 1", ":ACQ:STATE 0;:ALI:STATE 0"),
    ],
)
def test_forced_values_set_in_every_spelling(given, forced):
    text = f"*RST;{given};:CH1:SCA 1.0"
    if forced is None:
        refused(text, ":ACQUIRE:STOPAFTER")
    else:
        assert body(text) == f"*RST;{forced};:CH1:SCA 1.0"


def test_a_pinned_setting_given_twice_is_refused():
    """A SET? reply holds each setting once, so a second one is an edit."""
    refused(f"{RUNNING};:LOCK ALL", ":LOCK", "more than once")
    refused(f"{RUNNING};:ACQ:STATE 1", ":ACQ:STATE", "more than once")
    refused(f"{RUNNING};:ALIAS:STATE 1", ":ALIAS:STATE", "more than once")


@pytest.mark.parametrize("prefix", [":SET ", ":set ", "SET ", ":SET  "])
def test_leading_set_removed(prefix):
    assert body(prefix + RUNNING) == body(RUNNING)
    # Only at the start: a SET further in is no header a SET? holds.
    refused(f"{RUNNING};:SET 1", ":SET")


@pytest.mark.parametrize(
    "spelling",
    [":USBD:CONF", ":USBDEVICE:CONFIGURE", ":USBDevice:CONFigure", ":USBD:CONFIGURE"],
)
def test_usbdevice_other_than_usbtmc_refused(spelling):
    for value in ("IMAGE", "OFF", '"USBTMC"', "USBTMC2"):
        refused(f"{RUNNING};{spelling} {value}", spelling, "USBTMC")
    kept = f"{RUNNING};{spelling} USBTMC"
    assert body(kept).endswith(f"{spelling} USBTMC")
    assert body(f"{RUNNING};{spelling} usbtmc").endswith(f"{spelling} usbtmc")
    refused(f"{kept};{spelling} USBTMC", "more than once")


def test_unprintable_text_is_refused_naming_its_header():
    refused(f'{RUNNING};:CH2:LAB "a\x07b"', ":CH2:LAB", "printable")
    refused(f'{RUNNING};:CH2:LAB "café"', ":CH2:LAB", "printable")
    refused(f"{RUNNING}\n;:CH2:SCA 1.0", "printable")


def test_sims_own_learn_string_passes():
    sim = sim_module.SimMSO2000(serial="C000000")
    sim.channels["CH1"].scale = 1 / 17  # a str() spelling, as the sim can give
    text = sim._learn_string()
    result = check(text)
    assert result.ok, result.problem
    assert ":LOC NONE" in result.body and ";STATE 0;" in result.body


# The bench's own SET? replies, kept in research/, which is git-ignored and lives
# only on the builder's machine (as in tests/catalog/test_tek_mso2000_catalog.py).
BENCH_RESULTS = Path(__file__).resolve().parents[2] / "research" / "bench-results"
NO_RESEARCH = (
    "research/ is git-ignored and absent here: run this on the builder's machine"
)
# The settings a restore pins (design 8), by path in short form, and the value
# each is sent with: stopped, the panel unlocked, aliases off.
PINNED = {":ACQ:STATE": "0", ":LOC": "NONE", ":ALI": "0", ":ALI:STATE": "0"}
SHORT = {"ACQUIRE": "ACQ", "LOCK": "LOC", "ALIAS": "ALI"}


def paths(units: list[str]) -> list[str | None]:
    """Each unit's header path in short form, by the path rule: a header without
    a leading colon continues the path of the one before it; a common command
    (``*RST``) has none."""
    resolved: list[str | None] = []
    base = ""
    for unit in units:
        header = unit.strip().split(" ", 1)[0]
        if header.startswith("*"):
            resolved.append(None)
            continue
        nodes = [SHORT.get(n.upper(), n.upper()) for n in header.strip(":").split(":")]
        path = (":" if header.startswith(":") else base + ":") + ":".join(nodes)
        resolved.append(path)
        base = path.rsplit(":", 1)[0]
    return resolved


def unforced_difference(text: str, sent: str) -> str | None:
    """Where ``sent`` differs from the SET? reply ``text`` other than by a pinned
    setting sent with its forced value, by unit place only (never the text), or
    None. A leading SET and empty units are the reply's, not settings."""
    given = re.sub(r"^:?SET\s+", "", text, flags=re.IGNORECASE).split(";")
    given = [u for u in given if u.strip()]
    units_sent = sent.split(";")
    if len(units_sent) != len(given):
        return f"{len(given)} units given, {len(units_sent)} sent"
    for i, (was, now, where) in enumerate(zip(given, units_sent, paths(given))):
        pinned = None if where is None else PINNED.get(where)
        if pinned is not None:
            header, _, value = now.strip().partition(" ")
            if (header, value) != (was.strip().split(" ", 1)[0], pinned):
                return f"unit {i}, a pinned setting, isn't sent forced"
        elif now != was:
            return f"unit {i} isn't sent as given"
    return None


def test_only_the_pins_differ_in_what_a_learn_string_sends():
    # The comparison the bench's own replies are held to, on strings at hand:
    # the simulator's, and the bench's spellings for a scope saved running.
    sim = sim_module.SimMSO2000(serial="C000000")
    for text in (sim._learn_string(), RUNNING, f":SET {RUNNING};;:CH1:SCA 1.0"):
        assert unforced_difference(text, body(text)) is None, text
    # ...and it sees a setting changed, or a pin not forced.
    assert unforced_difference(RUNNING, body(RUNNING).replace("RUNST", "SEQ"))
    assert unforced_difference(RUNNING, body(RUNNING).replace("NONE", "ALL"))


def test_the_benchs_own_learn_strings_pass_with_only_the_pins_forced():
    """Each SET? reply the bench scope gave passes learn_check whole, and the
    body differs from it only where a pinned setting was forced. Nothing of the
    files is printed: a failure names the file and a unit's place only."""
    if not BENCH_RESULTS.is_dir():
        pytest.skip(NO_RESEARCH)
    files = sorted(BENCH_RESULTS.glob("scope-bench-*-setup-start.txt"))
    if not files:
        pytest.fail("no scope-bench-*-setup-start.txt in research/bench-results")
    for path in files:
        # The reply as the transport hands it over: without its terminator.
        text = path.read_text(encoding="utf-8").removesuffix("\n").removesuffix("\r")
        result = check(text)
        if not result.ok:
            pytest.fail(f"{path.name}: learn_check refused it")
        if problem := unforced_difference(text, result.body):
            pytest.fail(f"{path.name}: {problem}")
