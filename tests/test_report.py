"""A bench test's report: the commands it gives as evidence, what is blanked in it, the
link to the form, and the sheet that ``/mcp__beamfind__bench_test`` gives."""

import ast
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
from beamfind.instruments.siglent_sds import SiglentSDS
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.instruments.tek_tds2000 import TekTDS2000
from beamfind.report import _lacks
from tests.from_manual import acme_bench
from tests.test_app_swap import from_file
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
RIGOL = (ROOT / "deploy" / "examples" / "supply-rigol.toml").read_text(encoding="utf-8")
EXAMPLE = (ROOT / "deploy" / "bench.example.toml").read_text(encoding="utf-8")
EXAMPLE += RIGOL.replace("[units.supply", "[units.psu")
FORM = ROOT / ".github" / "ISSUE_TEMPLATE" / "bench-sheet-result.yml"
SHEETS = {
    "supply": "supply",
    "scope": "scope",
    "meter": "meter",
    "afg": "generator",
    "load": "load",
    "psu": "rigol-dp800",
}
# What a sheet calls its instrument, if that isn't its name on this bench.
CALLED = {"psu": "supply"}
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
        return {"string": '"Orion"', "bool": "ON"}.get(arg.type) or arg.values[0]

    given = ",".join(value(arg) for arg in form.args)
    block = " <4 bytes, sha256=0a1b>" if form.block_arg else ""
    return f"{page} {given}".strip() + block, reply if "?" in page else None


def acme(command, reply=None, **more):
    return sent("acme", command, reply, **more)


IDN = "ACME,AFG9999,1234567,SCPI:99.0 FV:3.0"
BEFORE = acme("SOURce1:FREQuency 77", ago=40)


@asynccontextmanager
async def unconfirmed_bench(tmp_path, monkeypatch):
    """A bench an hour after its start, with a model that nobody has confirmed.
    ``every`` has each command that its catalog cites, ``ends`` makes a report of a log
    and gives the commands in it, their last line and the whole result."""
    replies = {"SYSTem:ERRor?": '0,"No error"', "*IDN?": IDN}
    async with acme_bench(tmp_path, monkeypatch) as b:
        b.clock.sleep(3600)
        b.every = {
            page: acme(*whole_command(page, form, replies.get(page, "5")))
            for entry in b.catalog.entries
            for form in (entry.set, entry.query)
            if form and not form.refused and not entry.refused
            for page in form.manual_by_profile.get("acme", ())
        }

        async def ends(*records, **asked):
            log(b.app, *records)
            out = await reported(b, "acme", **asked)
            said = out.report.split("\n### ")[-1]
            return said, said.splitlines()[-2], out

        b.ends = ends
        yield b


async def test_the_commands_from_the_log(tmp_path, monkeypatch):
    """Each text once, of this instrument and that time only, and what nobody tried."""
    async with unconfirmed_bench(tmp_path, monkeypatch) as b:
        for page in ("*CLS", "TRIGger:SEQuence:SLOPe", "*ESR?"):
            del b.every[page]
        twice = b.every["*OPC?"]
        said, end, out = await b.ends(
            BEFORE, *b.every.values(), sent("other", "OUTPUT ON"), twice
        )
    lines = said.splitlines()
    assert "2x  *OPC?  ->  5" in lines and "1x  DISPlay:TEXT (text)" in lines
    assert not [word for word in ("OUTPUT ON", "77", "Orion") if word in said]
    # Neither makes the report incomplete: no sheet sends every setting, and nobody
    assert "Settings not tried (2): *CLS; TRIGger:SEQuence:SLOPe" in lines
    # can ask for a query that only a tool may send, or that's cited without its argument.
    others = "*ESR?; MEMory:STATe:LOCK?; MEMory:STATe:VALid?; TRACe:LOCK?"
    assert f"Queries not seen, which command_query doesn't take (4): {others}" in lines
    assert re.fullmatch(r"Every other cited query \(\d+\) was answered.*", end), said
    assert "command_query" not in out.next


async def test_what_keeps_a_model_unconfirmed(tmp_path, monkeypatch):
    """Each gap by itself, in a log that's otherwise whole."""
    async with unconfirmed_bench(tmp_path, monkeypatch) as b:
        opc = b.every.pop("*OPC?")
        whole = [BEFORE, *b.every.values(), opc]
        newer = {**b.every, "*IDN?": acme("*IDN?", IDN.replace("3.0", "3.1"))}
        lost = acme("*OPC?", errors=["AmbiguousIO: no reply to 'Orion'"])
        list_lost = acme("SYSTem:ERRor?", errors=["DeviceGone"])
        many = [acme(f"SOURce1:FREQuency {n + 1}") for n in range(1000)]
        rows = [
            (whole, None),
            (whole[:-1], "queries are missing (1)"),
            ([*whole[:-1], acme("*OPC?", " ")], "queries are missing (1)"),
            ([*whole[:-1], lost], "errors came back (1)"),
            ([*whole, acme("SYSTem:ERRor?", '-113,"Orion"')], "errors came back (1)"),
            ([*whole, list_lost], "errors came back (1)"),
            (
                [*whole, acme("SYSTem:ERRor?", "0 No Error")],
                None,
            ),  # as a Siglent has it
            ([*whole, acme("*IDN?", "5")], "wasn't this instrument's"),
            ([*whole, newer["*IDN?"]], "firmware changed"),
            ([BEFORE, *newer.values(), opc], "firmware changed"),  # since the log
            ([*whole, *many], "commands aren't shown"),
            (whole[1:], "the log starts after the test began"),
            ([*whole, '{"type": "comm'], "damaged (1)"),
            ([*whole, acme("*OPC?")], "damaged (1)"),  # neither a reply nor an error
            ([BEFORE, {**opc, "ago": 9}, *whole[1:]], "clock was set"),
            ([], "the log starts after the test began"),
        ]
        ends = [(await b.ends(*records), why) for records, why in rows]
        early = [{**BEFORE, "ago": 90}, *whole[1:]]
        ends.append((await b.ends(*early, minutes=70), "Beamfind restarted"))
        with monkeypatch.context() as small:
            small.setattr(report, "LOG_BYTES", 9000)
            ends.append((await b.ends(*whole), "only its newest part was read"))
        monkeypatch.setattr(journal, "time", SimpleNamespace(time=b.app.wall))
        with monkeypatch.context() as full, pytest.raises(journal.JournalError):
            full.setattr(b.app.journal, "_audit", tmp_path / "gone" / "audit.jsonl")
            full.setitem(b.app.journal._kinds, b.app.journal._audit, {})
            b.app.journal.audit(None, "acme", "*OPC", None, [])
        ends.append((await b.ends(*whole), "a command couldn't be recorded"))
    for (said, end, out), why in ends:
        begins = "INCOMPLETE: this can't" if why else "Every other cited query"
        assert end.startswith(begins) and (why or "") in end, (why, end)
        assert "Orion" not in said
        assert ("command_query" in out.next) is ("Queries missing" in said)


async def test_a_query_for_an_option_that_is_not_fitted_is_not_missing(tmp_path):
    """The simulated DP832 has no trigger option, so no query about its trigger lines
    ever goes out."""
    async with example_bench(tmp_path) as b:
        replies = {
            "*IDN?": "RIGOL TECHNOLOGIES,DP832,2345678,00.01.17",
            ":SYSTem:ERRor?": '0,"No error"',
        }
        cited = [
            page
            for entry in b.app.catalogs["psu"].entries
            if entry.query and not entry.refused
            for page in entry.query.manual_by_profile.get("dp832", ())
        ]
        asked = [page for page in cited if not page.startswith(":TRIGger")]
        before = sent("psu", ":SOURce1:VOLTage 1", ago=40)
        ends = []
        for pages in (asked, [page for page in asked if page != "*OPT?"]):
            said = (sent("psu", page, replies.get(page, "5")) for page in pages)
            log(b.app, before, *said)
            commands = (await reported(b, "psu")).report.split("\n### ")[-1]
            ends.append(commands.splitlines()[-2])
    assert len(cited) - len(asked) == 8
    assert ends[0].startswith("Every other cited query"), ends[0]
    assert "cited queries are missing (1)" in ends[1], ends[1]


BENCH_OF_ANNA = (
    EXAMPLE.replace('"C000000"', '"C012345"')
    # It begins the scope's.
    .replace('usb_serial = "1234567"          #', 'usb_serial = "C01234"  #')
    .replace('"A1B2C3D4"', '"A10KLMNP"')
    .replace('instrument_serial = "1234567"   # the meter', 'instrument_serial = "1"')
)
BENCH_OF_ANNA += """
[units.far]
driver = "tek_mso2000"
address = "10.0.0.1"
instrument_serial = "C777777"
wiring_date = 2026-12-26
wiring = { CH1 = "nothing" }
"""
ANNA = SimpleNamespace(pw_name="annab", pw_gecos="Anna Berg,,,", pw_dir="/people/annab")
SCOPE_IDN = "TEKTRONIX,MSO2024B,{},CF:91.1CT FV:v1.56"
IN_THE_LOG = [
    sent("scope", "*IDN?", SCOPE_IDN.format("C012345")),
    sent("meter", "*IDN?", "FLUKE, 45, 1, 2.5 D2.0"),
    sent("supply", "*IDN?", "KEITHLEY INSTRUMENTS,2230-30-1,9876543,1.15-1.03"),
    sent("afg", "*IDN?", "TEKTRONIX,AFG2021,0000012,SCPI:99.0 FV:1.1.9"),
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
LOGGED = ["coolant", "isotope", "reactor", "orion", "private", "88"]
READINGS = "1.0 V, 1 A, 11 Ω, 12 V, 2026-12-23, 0.1234567 V, 4096, serial at 9600 baud"
READINGS += ", 10.001 V, 110.0.0.1, 10.0.0.15"  # and no address of this bench
# The instrument, the computer's name and Claude's words, then what must be gone from
# them, compared without case, and what has to stay.
PRIVATE = [
    ("scope", "pc", "nothing", LOGGED, ["v1.56", "nothing"]),
    ("meter", "pc", READINGS, [], [READINGS, "45, (serial number left out), 2.5 D2.0"]),
    ("scope", "pc", "c012345 or C01-2345 or C 012 345", ["2345", " 345", "]5"], []),
    ("scope", "pc", "S/N C01 2345, serial 123 4567", ["2345", "4567"], []),
    ("scope", "pc", "C01\u200b2345 or 0000012", ["2345", "000"], []),
    ("scope", "pc", "cable A10-KLMNP, supply C01234", ["klmnp", "c01234"], []),
    ("scope", "pc", "SN9876543x", ["9876", "6543"], []),
    ("scope", "pc", "/dev/serial/by-id/usb-FTDI_ZX81QQ-if00", ["zx81"], []),
    ("scope", "pc", SCOPE_IDN.format("7777"), ["7777"], []),
    ("scope", "pc", '"usb_serial": "B7", S/N 42Z', ['"b7"', "42z"], []),
    ("scope", "Bergs-Laptop", "bergs-laptop.fritz.box, BERGS LAPTOP", ["laptop"], []),
    ("scope", "pc", "Annab ran it; Anna Berg watched", ["anna", "berg"], []),
    ("scope", "pc", "/people/annab/x.png", ["people", "x.png"], []),
    ("scope", "pc", "/home/zoe/Blue Project/plan", ["zoe", "blue", "plan"], []),
    # Few different digits, which a serial number of them wouldn't be looked for by.
    ("scope", "pc", "10.0.0.1:111, s-10-0-0-1.lan", ["10.0", "10-0"], []),
    ("scope", "pc", "10_0_0_1 10 0 0 1 10.0.0.1.2026", ["10_0", "10 0", "10.0"], []),
    ("scope", "pc", "ssh lena@otherhost", ["lena", "otherhost"], []),
    # A computer called like something of Beamfind's own takes nothing of that away.
    ("scope", "scale", "on scale", ["on scale"], ["CH1:SCAle?"]),
    ("scope", "beamfind", "on beamfind", ["on beamfind"], ["Beamfind 0."]),
    ("scope", "scope", "on scope", ["on scope"], ["?\n\nScope\n", "MSO2024B"]),
]


@pytest.mark.parametrize("model", ["SDS802X HD", "TDS 1002B"])
def test_a_channel_that_a_scope_hasnt_got_is_not_missing(model):
    rows = {row.idn_model: row for row in [*SiglentSDS.models, *TekTDS2000.models]}
    last = SimpleNamespace(row=rows[model])
    asks = (":CHANnel2:SCALe?", ":CHANnel3:SCALe?", "CH4:SCAle?", ":TIMebase:SCALe?")
    assert [_lacks(last, text) for text in asks] == [False, True, True, False]


async def test_nothing_private_gets_out(tmp_path, monkeypatch):
    """In the report or the link, wherever it was and however it was written, and
    nothing else is lost."""
    monkeypatch.setattr(report.pwd, "getpwuid", lambda uid: ANNA)
    wrong = []
    async with example_bench(tmp_path, BENCH_OF_ANNA) as b:
        log(b.app, sent("scope", "*IDN?", ago=50), *IN_THE_LOG)
        for unit, computer, words, gone, stays in PRIVATE:
            monkeypatch.setattr(report.socket, "gethostname", lambda pc=computer: pc)
            out = await reported(b, unit, mismatch=words, result=words)
            everything = "\n".join([out.report, *filled(out.link).values()])
            left = [part for part in gone if part in everything.lower()]
            lost = [part for part in stays if part not in out.report]
            wrong += [(words, left, lost)] * bool(left or lost)
            assert "too short" in out.next  # the meter's is a "1"
    assert not wrong


async def test_the_link(tmp_path, monkeypatch):
    """Every field arrives whole; what doesn't fit is named; a safety problem has none."""
    nasty = (
        "50 % & a#b? | <b>x</b> ![t](http://x)\n@anna #12 1\u202e µA + 1;2=3\n```\nopen"
    )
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
            assert fields[name] == nasty.replace("```", "'''").replace("\u202e", " ")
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
            page = (ROOT / "bench-sheets" / f"{sheet}.md").read_text(encoding="utf-8")
            assert page.strip() in said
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


def calls_in(page):
    """Each call that a sheet writes out: the tool, and its arguments by name. What stands
    between angle brackets is for Claude to fill in, and gives None."""
    for found in re.finditer(r"\b([a-z]+_[a-z_]+)\((?!\))", page):
        text, depth, end = page[found.end() - 1 :], 0, 0
        for end, c in enumerate(text, 1):
            depth += (c == "(") - (c == ")")
            if not depth:
                break
        given = re.sub(r'"?<[^>]+>"?', "None", text[:end])
        given = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", given))
        call = ast.parse(f"f{given}", mode="eval").body
        yield found[1], {k.arg: ast.literal_eval(k.value) for k in call.keywords}


async def test_every_tool_and_argument_that_a_sheet_names_exists(tmp_path):
    async with example_bench(tmp_path) as b:
        tools = {spec.name: spec for spec in b.app.registry.specs()}
    # A scope of the same type has a sheet of its own.
    for unit, sheet in (*SHEETS.items(), ("scope", "scope-tds")):
        said = (ROOT / "bench-sheets" / f"{sheet}.md").read_text(encoding="utf-8")
        said += (ROOT / "bench-sheets" / "result.md").read_text(encoding="utf-8")
        name = rf"\b{CALLED.get(unit, unit)}_(?!(?:volts|amps)_cap)"
        said = re.sub(name, f"{unit}_", said)
        named = set(re.findall(rf"\b(?:bench|command|{unit})_[a-z_]+(?=[(`])", said))
        assert f"{unit}_status" in named and "bench_report" in named
        assert named <= tools.keys()
        calls = list(calls_in(said))
        assert len(calls) > 5, sheet
        for tool, given in calls:
            model = tools[tool].input_model
            assert given.keys() <= model.model_fields.keys(), (sheet, tool, given)
            if None not in given.values():
                model.model_validate(given)
