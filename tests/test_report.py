"""A bench test's report: the commands it gives as evidence, what is blanked in it, the
link to the form, and the sheet that ``/mcp__beamfind__bench_test`` gives."""

import json
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from beamfind import journal, report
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


async def reported(bench, unit, *, minutes=30, **asked):
    began = datetime.fromtimestamp(bench.app.wall() - 60 * minutes, UTC).isoformat()
    asked = {
        "instrument": unit,
        "sheet": SHEETS[unit],
        "began": began,
        **ASKED,
        **asked,
    }
    result = await bench.call("bench_report", **asked)
    assert not result.is_error, text(result)
    return SimpleNamespace(**result.structured_content)


def filled(link):
    """The form's fields as GitHub reads them from the link."""
    return {name: value for name, [value] in parse_qs(urlsplit(link).query).items()}


def whole_command(page, form, reply):
    """A cited text with arguments that the form takes, and its reply if it has one."""

    def value(arg):
        if arg.type in ("number", "int"):
            return f"{1 if arg.min is None else arg.min:.6g}"
        return {"string": '"text"', "bool": "ON"}.get(arg.type) or arg.values[0]

    given = ",".join(value(arg) for arg in form.args)
    block = " <4 bytes, sha256=0a1b>" if form.block_arg else ""
    return f"{page} {given}".strip() + block, reply if "?" in page else None


async def test_the_commands_and_what_is_missing(tmp_path, monkeypatch):
    """Each text once, of this instrument and that time only. "Nothing is missing" is
    said only if every cited command worked and nothing else speaks against it."""
    monkeypatch.setitem(SHEETS, "acme", "generator")
    async with acme_bench(tmp_path, monkeypatch) as b:
        b.clock.sleep(3600)
        idn = "ACME,AFG9999,1234567,SCPI:99.0 FV:3.0"
        replies = {"SYSTem:ERRor?": '0,"No error"', "*IDN?": idn}
        every = {}
        for entry in b.catalog.entries:
            for form in filter(None, (entry.set, entry.query)):
                pages = form.manual_by_profile.get("acme", {})
                if form.refused or entry.refused:
                    continue
                for page in list(pages):
                    command, reply = whole_command(page, form, replies.get(page, "5"))
                    if reply:  # a query is cited by its exact text
                        pages[command] = pages.pop(page)
                    every[page] = sent("acme", command, reply)
        before = sent("acme", "SOURce1:FREQuency 77", ago=40)
        last = every.pop("*OPC?")
        whole = [before, *every.values(), sent("other", "OUTPUT ON"), last]

        async def ends(*records, **asked):
            log(b.app, *records)
            said = (await reported(b, "acme", **asked)).report.split("\n### ")[-1]
            return said, said.splitlines()[-2]

        said, end = await ends(*whole, last)
        assert re.search(r"^2x  \*OPC\?  ->  5$", said, re.MULTILINE)
        assert "OUTPUT ON" not in said and "77" not in said
        assert end.startswith("Nothing is missing"), said

        def acme(command, reply=None, **more):
            return sent("acme", command, reply, **more)

        lost = acme("*OPC?", errors=["AmbiguousIO: no reply to 'Orion'"])
        many = [acme(f"SOURce1:FREQuency {n + 1}") for n in range(200)]
        for records, why in (
            (whole[:-1], "cited commands are missing (1)"),
            ([*whole[:-1], lost], "errors came back (1)"),
            ([*whole, acme("SYSTem:ERRor?", '-113,"Orion"')], "errors came back (1)"),
            (
                [*whole, acme("SYSTem:ERRor?", errors=["DeviceGone"])],
                "errors came back",
            ),
            ([*whole, acme("*IDN?", "5")], "wasn't this instrument's"),
            ([*whole, acme("*IDN?", idn.replace("3.0", "3.1"))], "firmware changed"),
            ([*whole[:-1], *many, last], "commands aren't shown"),
            (whole[1:], "the log starts after the test began"),
            ([*whole, '{"type": "comm'], "damaged (1)"),
            ([*whole, acme("*OPC?")], "damaged (1)"),  # neither a reply nor an error
            ([before, {**last, "ago": 9}, *whole[1:]], "clock was set"),
            ([], "the log starts after the test began"),
        ):
            said, end = await ends(*records)
            assert end.startswith("INCOMPLETE: this can't") and why in end, why
            assert "Orion" not in said
            assert ("*OPC?" in said) is (why != "commands aren't shown")
        assert "No command was found in what's left of the log" in said
        said, end = await ends({**before, "ago": 90}, *whole[1:], minutes=70)
        assert "Beamfind restarted in that time" in end
        monkeypatch.setattr(journal, "time", SimpleNamespace(time=b.app.wall))
        with monkeypatch.context() as full, pytest.raises(journal.JournalError):
            full.setattr(b.app.journal, "_audit", tmp_path / "gone" / "audit.jsonl")
            full.setitem(b.app.journal._kinds, b.app.journal._audit, {})
            b.app.journal.audit(None, "acme", "*OPC", None, [])
        said, end = await ends(*whole)
        assert "a command couldn't be recorded" in end


BENCH_OF_ANNA = (
    EXAMPLE.replace('"C000000"', '"C012345"')
    # It begins the scope's.
    .replace('usb_serial = "1234567"          #', 'usb_serial = "C01234"  #')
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
        sent("scope", "*IDN?", "OTHER,M1,88,1.0"),
        sent("scope", "CH1:SCAle?", errors=["ToolError: expected 'C012345'"]),
        sent("scope", 'D0:LABel "Reactor"'),
        sent("scope", "D0:LABel?", "COOLANT"),
        sent("scope", "D0:LABel?", "ISOTOPE"),
        sent("scope", "SET?", ':CH1:LABEL "Orion"'),
        sent("scope", ':CH1:LABEL "Orion";:ACQ:STATE 0'),
        sent("scope", "HARDCopy START", "PRIVATE"),
        sent("scope", "ALLEv?", '256,"File not found; Orion.tfw"'),
    ]
    in_words = {
        "serial c012345, or C01-2345, or C 012 345": ["2345", " 345", "]5"],
        "S/N C01 2345, serial 123 4567": ["2345", "4567"],
        "SN9876543x": ["9876", "6543"],
        "/dev/serial/by-id/usb-FTDI_Cable_ZX81QQ-if00": ["zx81"],
        idn.format("7777"): ["7777"],
        '"usb_serial": "B7", S/N 42Z': ['"b7"', "42z"],
        "on bergs-laptop.fritz.box and BERGS LAPTOP": ["laptop"],
        "Annab ran it; Anna Berg watched": ["anna", "berg"],
        "/srv/people/annab/x.png /home/zoe/Blue Project/plan": [
            "people",
            "zoe",
            "plan",
        ],
        "ssh lena@otherhost": ["lena", "otherhost"],
    }
    readings = "1.0 V, 1 A, 11 Ω, 0.1234567 V, 4096, serial at 9600 baud"
    gone = {"coolant", "isotope", "reactor", "orion", "private", "88"}.union(
        *in_words.values()
    )
    async with example_bench(tmp_path, BENCH_OF_ANNA) as b:
        log(b.app, sent("scope", "*IDN?", ago=50), *in_the_log)
        words = "\n".join(in_words)
        for field in ("result", "mismatch"):
            out = await reported(b, "scope", **{field: f"{words}\n{readings}"})
            assert {"commands", "result", "mismatch"} <= filled(out.link).keys()
            for whole in (out.report, *filled(out.link).values()):
                whole = whole.replace("0.1234567 V", "")
                assert not [part for part in gone if part in whole.lower()]
            assert readings in out.report and "v1.56" in out.report
        assert sum(int(line.split(": ")[1]) for line in out.blanked) >= len(in_words)
        # The meter's own serial number is a "1".
        log(b.app, sent("meter", "*IDN?", "FLUKE, 45, 1, 2.5 D2.0"))
        out = await reported(b, "meter", result=readings)
        assert (
            readings in out.report
            and "45, (serial number left out), 2.5 D2.0" in out.report
        )
        assert "too short" in out.next
        # A computer called "scope" takes neither the sheet nor the model with it.
        monkeypatch.setattr(report.socket, "gethostname", lambda: "scope")
        out = await reported(b, "scope", result="scope")
        assert filled(out.link)["title"] == "Scope sheet: MSO2024B"
        assert filled(out.link)["result"] == report.MARK


async def test_the_link(tmp_path, monkeypatch):
    """Every field arrives whole; what doesn't fit is named; a safety problem has none."""
    nasty = "50 % & a#b? | <b>x</b> ![t](http://x)\n@anna #12 100 µA + 1;2=3\n```\nopen"
    async with example_bench(tmp_path) as b:
        log(b.app, sent("supply", "SYSTEM:POSETUP?", "a`|</details>\n```\n", ago=5))
        out = await reported(b, "supply", mismatch=nasty, result=nasty, parts="1 to 3")
        assert out.link.startswith(report.NEW_ISSUE) and not out.paste
        fields = filled(out.link)
        assert fields["template"] == FORM.name
        assert fields["title"] == "Supply sheet: 2230-30-1"
        assert (fields["sheet"], fields["parts"]) == ("Supply", "1 to 3")
        assert (fields["model"], fields["firmware"]) == ("2230-30-1", "1.15-1.03")
        for name in ("mismatch", "result"):
            assert fields[name] == nasty.replace("```", "'''")
        for name in ("mismatch", "result", "commands"):
            assert f"```text\n{fields[name]}\n```" in out.report
            assert "```" not in fields[name]

        worker = b.app.workers["supply"]
        odd = replace(worker._last_identity, firmware="1.15 @alice #12 <b>x</b>")
        monkeypatch.setattr(worker, "_last_identity", odd)
        assert "alice" not in repr(await reported(b, "supply"))
        with pytest.raises(AssertionError, match="parts"):
            await reported(b, "supply", parts="1\n3")

        log(b.app, *(sent("supply", f"VOLTAGE {n / 10}") for n in range(200)))
        for words, versions, left_out in (
            (700, "", {"commands"}),
            (1200, "", {"commands", "result"}),
            (1200, "v" * 6000, {"commands", "result", "mismatch", "versions"}),
        ):
            monkeypatch.setattr(report, "_versions", lambda said=versions: said)
            out = await reported(b, "supply", result="word " * words)
            assert len(out.link) <= report.LINK_MAX
            # An empty field isn't read back from a link.
            there = filled(out.link).keys() | ({"versions"} - {versions and "versions"})
            assert report.FIELDS.keys() - there == left_out
            assert out.paste == [f for i, f in report.FIELDS.items() if i in left_out]
            assert "VOLTAGE 19.9" in out.report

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
            [began] = re.findall(r"began at `(.+?)`", said)
            assert datetime.fromisoformat(began).timestamp() == int(b.app.wall())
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
    # What Claude wrote is shown there as it's typed, so nothing in it comes alive.
    shown = re.findall(
        r"id: (\w+)\n(?:      .+\n|    attributes:\n)+?      render: text", form
    )
    assert tuple(shown) == report.LITERAL


async def test_every_tool_that_a_sheet_names_exists(tmp_path):
    async with example_bench(tmp_path) as b:
        tools = {spec.name for spec in b.app.registry.specs()}
    for unit, sheet in SHEETS.items():
        said = (ROOT / "bench-sheets" / f"{sheet}.md").read_text(encoding="utf-8")
        said += (ROOT / "bench-sheets" / "result.md").read_text(encoding="utf-8")
        named = set(re.findall(rf"\b(?:bench|command|{unit})_[a-z_]+(?=[(`])", said))
        assert f"{unit}_status" in named and "bench_report" in named
        assert named <= tools
