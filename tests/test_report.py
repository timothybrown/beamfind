"""A bench test's report: the commands it gives as evidence, what is blanked in it, the
link to the form, and the sheet that ``/mcp__beamfind__bench_test`` gives."""

import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from beamfind import report
from beamfind.instruments.tek_afg import TekAFGFamily
from tests.from_manual import acme_bench
from tests.test_app_swap import from_file
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "deploy" / "bench.example.toml").read_text(encoding="utf-8")
FORM = ROOT / ".github" / "ISSUE_TEMPLATE" / "bench-sheet-result.yml"
SHEETS = {
    "supply": "supply",
    "scope": "scope",
    "meter": "meter",
    "afg": "generator",
    "load": "load",
}
ASKED = {
    "minutes": 30,
    "parts": "1 to 3",
    "mismatch": "None",
    "result": "| 1 | matched |",
    "safety_problem": False,
}


@asynccontextmanager
async def example_bench(tmp_path, body=EXAMPLE):
    """The example bench, with one of each kind of instrument, an hour after its start."""
    app = from_file(write_bench(tmp_path, body))
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        app.sleep(3600)

        async def call(tool, **arguments):
            return await client.call_tool(tool, arguments)

        yield SimpleNamespace(app=app, client=client, call=call)


def sent(unit, command, reply=None, *, ago=10, errors=()):
    """An audit record of a command sent ``ago`` minutes ago, for ``log``."""
    fields = {"session_id": None, "unit": unit, "op_id": None, "command": command}
    return {
        "type": "command",
        "ago": ago,
        **fields,
        "reply": reply,
        "errors": [*errors],
    }


def log(app, *records):
    """Make the audit log these records, oldest first; a string is a damaged line."""
    lines = []
    for record in records:
        if isinstance(record, dict):
            record = dict(record)
            record["wall_time"] = app.wall() - 60 * record.pop("ago")
            record = json.dumps(record)
        lines.append(f"{record}\n")
    (app.config.state_dir / "audit.jsonl").write_text("".join(lines))


async def reported(bench, unit, **asked):
    asked = {"instrument": unit, "sheet": SHEETS[unit], **ASKED, **asked}
    result = await bench.call("bench_report", **asked)
    assert not result.is_error, text(result)
    return SimpleNamespace(**result.structured_content)


def filled(link):
    """The form's fields as GitHub reads them from the link."""
    return {name: value for name, [value] in parse_qs(urlsplit(link).query).items()}


async def test_the_commands_and_what_is_missing(tmp_path, monkeypatch):
    """Each text once, of this instrument and that time only. "Nothing is missing" is
    said only of a whole log in which every cited command went out and worked."""
    monkeypatch.setitem(SHEETS, "acme", "generator")
    async with acme_bench(tmp_path, monkeypatch) as b:
        b.clock.sleep(3600)
        cited = [
            page
            for entry in b.catalog.entries
            for form in (entry.set, entry.query)
            if form and not form.refused and not entry.refused
            for page in form.manual_by_profile.get("acme", ())
        ]
        before = sent("acme", "SOURce1:FREQuency:CW 77", ago=40)
        replies = {"SYSTem:ERRor?": '0,"No error"'}
        every = [
            sent("acme", page, replies.get(page, "5") if "?" in page else None)
            for page in cited
        ]
        other = sent("other", "OUTPUT ON")
        last = every.pop(cited.index("*OPC?"))
        log(b.app, before, *every, other, last, last)
        said = (await reported(b, "acme")).report
        assert re.search(r"^2x +\*OPC\? +-> +5$", said, re.MULTILINE)
        assert said.count("*OPC?") == 1
        assert "OUTPUT ON" not in said and "77" not in said
        assert "Nothing is missing" in said and "INCOMPLETE" not in said

        lost = sent("acme", "*OPC?", errors=["AmbiguousIO: no reply"])
        refused = [
            sent("acme", "SYSTem:ERRor?", '0,"No error"'),
            sent("acme", "OUTPut1 ON"),
            sent("acme", "SYSTem:ERRor?", '-113,"Undefined header"'),
        ]
        set_worked = [r for r in every if r["command"] != "OUTPut1"]
        for records, minutes, missing, why in (
            ([before, *every], 30, "*OPC?", None),
            ([before, *every, lost], 30, "*OPC?", None),
            ([before, *set_worked, last, *refused], 30, "OUTPut1", None),
            ([*every, last], 30, None, "starts"),
            ([before, *every, '{"type": "comm', last], 30, None, "1 line"),
            ([{**before, "ago": 90}, *every, last], 80, None, "restarted"),
            ([before], 30, "*OPC?", None),
        ):
            log(b.app, *records)
            said = (await reported(b, "acme", minutes=minutes)).report
            assert "Nothing is missing" not in said
            assert ("INCOMPLETE" in said) is (why is not None)
            assert why is None or why in said
            gone = re.findall(r"^(?:Missing|Not in what).*: (.*)$", said, re.MULTILINE)
            assert [missing in line.split("; ") for line in gone] == [True] * bool(
                missing
            )
            if lost in records:
                assert "AmbiguousIO: no reply" in said
            if refused[-1] in records:
                assert said.count("-113") == 2  # with the setting, and by itself


BENCH_OF_ANNA = (
    EXAMPLE.replace('"C000000"', '"C012345"')
    # Without its zeros it begins another one, 9876543.
    .replace('usb_serial = "1234567"          #', 'usb_serial = "00098765"  #')
    .replace('"A1B2C3D4"', '"A10KLMNP"')
    .replace('instrument_serial = "1234567"   # the meter', 'instrument_serial = "1"')
)


async def test_nothing_private_gets_out(tmp_path, monkeypatch):
    """In the report or the link, wherever it was and however it was written. ``left``
    is what must be gone, compared without case."""
    who = SimpleNamespace(
        pw_name="annab", pw_gecos="Anna Berg,,,", pw_dir="/srv/people/annab"
    )
    monkeypatch.setattr(report.pwd, "getpwuid", lambda uid: who)
    monkeypatch.setattr(report.socket, "gethostname", lambda: "Bergs-Laptop")
    idn = "TEKTRONIX,MSO2024B,{},CF:91.1CT FV:v1.56"
    in_the_log = [
        sent("scope", "*IDN?", idn.format("C012345")),
        sent("supply", "*IDN?", "KEITHLEY INSTRUMENTS,2230-30-1,9876543,1.15-1.03"),
        sent("scope", "CH1:SCAle?", errors=["serial: expected 'C012345'" + "x" * 300]),
        sent("scope", "CH2:SCAle?", errors=["y" * 188 + " from C012345, and more"]),
        sent("scope", 'D0:LABel "Reactor"'),
        sent("scope", "D1:LABel?", '"Coolant"'),
        sent("scope", "SET?", ':CH1:LABEL "Isotope";:CH2:SCALE 1'),
    ]
    in_words = {
        "serial c012345, or C01-2345, or C 012 345": ["2345", " 345"],
        "it begins C0123… and C01234...": ["c0123"],
        "SN9876543x": ["9876", "6543", "]43"],
        "/dev/serial/by-id/usb-FTDI_Cable_ZX81QQ-if00": ["zx81"],
        idn.format("7777"): ["7777"],
        '"usb_serial": "B7", S/N 42Z': ['"b7"', "42z"],
        "on bergs-laptop.fritz.box and BERGS LAPTOP": ["laptop"],
        "Annab ran it; Anna Berg watched": ["anna", "berg"],
        "/srv/people/annab/x.png /home/zoe/plan.txt": ["people", "zoe", "plan"],
        "ssh lena@otherhost": ["lena", "otherhost"],
        "D0 is called REACTOR": ["reactor"],
    }
    readings = "1.0 V, 1 A, 11 Ω, 0.1, 4096, serial at 9600 baud"
    gone = {"coolant", "isotope"}.union(*in_words.values())
    async with example_bench(tmp_path, BENCH_OF_ANNA) as b:
        log(b.app, sent("scope", "*IDN?", ago=50), *in_the_log)
        words = "\n".join(in_words)
        for field in ("result", "mismatch"):
            out = await reported(b, "scope", **{field: f"{words}\n{readings}"})
            assert {"commands", "result", "mismatch"} <= filled(out.link).keys()
            for whole in (out.report, *filled(out.link).values()):
                assert not [part for part in gone if part in whole.lower()]
            assert readings in out.report and "v1.56" in out.report
        assert sum(int(line.split(": ")[1]) for line in out.blanked) >= len(in_words)
        # The meter's own serial number is a "1".
        log(b.app, sent("meter", "*IDN?", "FLUKE, 45, 1, 2.5 D2.0"))
        out = await reported(b, "meter", result=readings)
        assert readings in out.report and "FLUKE, 45, [blanked], 2.5" in out.report
        assert "too short" in out.next


async def test_the_link(tmp_path):
    """Every field arrives whole; what doesn't fit is named; a safety problem has none."""
    nasty = "50 % & a#b? | <b>x</b> </details>\n@anna #12 100 µA + 1;2=3\n```\nopen"
    async with example_bench(tmp_path) as b:
        log(b.app, sent("supply", "*IDN?", 'a`|</details>@x#1&%0A"\n```\n', ago=5))
        out = await reported(b, "supply", mismatch=nasty, result=nasty, parts="1 & 2")
        assert out.link.startswith(report.NEW_ISSUE) and not out.paste
        fields = filled(out.link)
        assert fields["template"] == FORM.name
        assert (fields["sheet"], fields["parts"]) == ("Supply", "1 & 2")
        assert (fields["model"], fields["firmware"]) == ("2230-30-1", "1.15-1.03")
        for name in ("mismatch", "result"):
            assert fields[name].replace("\u200b", "") == f"{nasty}\n```"
            assert not re.search(r"@\w|#\d|<[\w/]", fields[name])
        assert "\\n```" in fields["commands"]  # one line, so it can't end its block
        for name in ("mismatch", "result", "commands", "versions"):
            assert fields[name] in out.report

        for words, left_out in ((1200, {"commands", "result"}), (700, {"commands"})):
            many = [sent("supply", f"VOLTAGE {n}.5") for n in range(200)]
            log(b.app, *many)
            out = await reported(b, "supply", result="word " * words)
            assert len(out.link) <= report.LINK_MAX
            assert report.FIELDS.keys() - filled(out.link).keys() == left_out
            assert out.paste == [f for i, f in report.FIELDS.items() if i in left_out]
            assert "VOLTAGE 199.5" in out.report

        out = await reported(b, "supply", safety_problem=True)
        assert out.link is None and "issues/new" not in repr(out)
        assert "Report a vulnerability" in out.next


async def test_the_prompt_gives_each_instrument_its_sheet(tmp_path, monkeypatch):
    async with example_bench(tmp_path) as b:

        async def given(**arguments):
            got = await b.client.get_prompt("bench_test", arguments)
            return got.messages[0].content.text

        prompts = {p.name: p for p in (await b.client.list_prompts()).prompts}
        assert [a.name for a in prompts["bench_test"].arguments] == ["instrument"]
        for unit, sheet in SHEETS.items():
            said = await given(instrument=unit)
            assert f"# {sheet.capitalize()} sheet" in said
            assert "# Bench sheet result" in said and f"`{unit}`" in said
        for arguments in ({}, {"instrument": "nosuch"}):
            said = await given(**arguments)
            assert all(unit in said for unit in SHEETS) and " sheet\n" not in said
        monkeypatch.setattr(TekAFGFamily, "bench_sheet", None)
        said = await given(instrument="afg")
        assert "no bench sheet" in said and "# Generator sheet" not in said


def test_the_form_has_every_field_that_the_link_fills():
    form = FORM.read_text(encoding="utf-8")
    found = re.findall(
        r"- type: (\w+)\n    id: (\w+)\n    attributes:\n      label: (.+)", form
    )
    assert {i: label for _, i, label in found} == report.FIELDS
    # GitHub fills only text fields from a link.
    assert {kind for kind, *_ in found} <= {"input", "textarea"}


async def test_every_tool_that_a_sheet_names_exists(tmp_path):
    async with example_bench(tmp_path) as b:
        tools = {spec.name for spec in b.app.registry.specs()}
    for unit, sheet in SHEETS.items():
        said = (ROOT / "bench-sheets" / f"{sheet}.md").read_text(encoding="utf-8")
        said += (ROOT / "bench-sheets" / "result.md").read_text(encoding="utf-8")
        named = set(re.findall(rf"\b(?:bench|command|{unit})_[a-z_]+(?=[(`])", said))
        assert f"{unit}_status" in named and "bench_report" in named
        assert named <= tools
