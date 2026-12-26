"""An instrument behind a network adapter that is asked who it is with another question than
``*IDN?``, such as Tektronix's ``ID?``: the 34461A's driver with that question, through the
real service, setup and transport."""

import json

import pytest

from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.keysight34461a import Keysight34461A
from beamfind.transports.open import Usbtmc
from tests import test_adapter_asks as asks
from tests.conftest import FakeClock
from tests.test_app_swap import write_bench
from tests.test_setup_tools import edited, served, text

pytestmark = pytest.mark.anyio
# As long as a Tektronix 2465B's, but with a serial number
WHO = "ID KT/34461A,V81.1,SYS:FV10,BB:FV02,SN:KT1234567,GPIB:FV04;"
TAIL = "461A,V81.1,CTT:FV01,GPIB:FV04;"  # with three commas, as *IDN?'s answer has
REPORT = {
    "instrument": "meter",
    "parts": "1",
    "mismatch": "None",
    "result": "KT1234567 matched",
}
REPORT |= {"safety_problem": False, "began": "2026-01-01T00:00:00Z"}
QUESTION = IdentitySequence(question="ID?")


class Named(asks.Answers):
    """``installed`` puts a driver that builds on it into the drivers folder."""

    model = "answers"
    identity_sequence = QUESTION
    catalog = None  # the file, once ``named`` has written it

    @classmethod
    def catalog_path(cls):
        return Named.catalog

    @classmethod
    def identity_fields(cls, reply):
        maker, rest = reply.removeprefix("ID ").rstrip(";").split("/")
        model, version, *parts = rest.split(",")
        maker = "Keysight Technologies" if maker == "KT" else maker
        serial = next((p[3:] for p in parts if p.startswith("SN:")), "none")
        return [maker, model, serial, version]


@pytest.fixture(autouse=True)
def named(tmp_path_factory, monkeypatch):
    """Its catalog, and a meter that knows the one question and not the other."""
    data = json.loads(Keysight34461A.catalog_path().read_text())
    [entry] = [e for e in data["entries"] if e.get("id") == "common.idn"]
    text = json.dumps(entry).replace("*IDN", "ID")
    data["entries"][data["entries"].index(entry)] = json.loads(text)
    Named.catalog = tmp_path_factory.mktemp("named") / Keysight34461A.catalog_file
    Named.catalog.write_text(json.dumps(data))
    index = Keysight34461A.index_path()
    Named.catalog.with_name(index.name).write_text(index.read_text())
    monkeypatch.setattr(asks, "Answers", Named)
    hear = asks.OnTheBus.hear

    def heard(self, data, end):
        if data != b"ID?\n":
            return hear(self, data.replace(b"*IDN?", b"FOO?"), end)
        self.heard.append("ID?")
        self.sim._reply = None
        self.said = f"{self.who}\n".encode()
        return 0

    say = asks.OnTheBus.say

    def said(self, size, wait_s):
        reply, self.said = self.said, None
        return say(self, size, wait_s) if reply is None else (0.0, reply, True)

    monkeypatch.setattr(asks.OnTheBus, "who", WHO, raising=False)
    monkeypatch.setattr(asks.OnTheBus, "said", None, raising=False)
    monkeypatch.setattr(asks.OnTheBus, "hear", heard)
    monkeypatch.setattr(asks.OnTheBus, "say", said)


@pytest.mark.parametrize("who", [WHO, WHO.replace("34461A", "34401A"), "E 101;"])
async def test_the_adapter_is_asked_as_ever_and_the_instrument_its_own_question(
    tmp_path, who
):
    """Once, and *IDN? never reaches it. A stranger gets nothing more."""
    async with asks.bench(tmp_path, lambda b: setattr(b.meter, "who", who)) as b:
        for _ in range(3):
            status = await b.call("meter_status")
            assert status.is_error is (who != WHO), text(status)
        assert b.adapter.heard == [b"*IDN?\n"] and b.meter.heard[0] == "ID?"
        assert b.meter.heard.count("ID?") == 1 and "*IDN?" not in b.meter.heard
        if who != WHO:
            assert b.meter.heard == ["ID?"]
            assert "was asked ID? once" in text(status)
            return
        # What the adapter answered isn't counted against the instrument in a report.
        report = (await b.call("bench_report", **REPORT)).structured_content
        assert "aren't shown" not in report["report"]
        assert "ID?  ->  34461A, (serial number left out), V81.1" in report["report"]
        assert "KT1234567" not in str(report)
        # Once it has said who it is, a reply that makes no sense doesn't end that. Another
        # instrument's does.
        for reply, asked_again in (
            (TAIL, True),
            (WHO, True),
            ("ID HP/5334A,V1;", False),
        ):
            b.meter.who = reply
            b.server.hang_up()
            status = await b.call("meter_status")
            assert status.is_error is (reply != WHO)
            assert ("isn't how a" in text(status)) is (reply == TAIL)
            count = b.meter.heard.count("ID?")
            await b.call("meter_status")
            assert (b.meter.heard.count("ID?") > count) is (reply == TAIL), asked_again


async def test_setup_says_the_question_and_sends_that_alone(tmp_path, monkeypatch):
    b = asks.behind_one(FakeClock())
    async with served(asks.installed(write_bench(tmp_path))) as (app, client):
        call = await asks.reachable(monkeypatch, b, app)(client.call_tool)
        assert "ID? goes once to the instrument at link. Nothing" in call["sends"]
        assert "*IDN? once, to whatever answers at this address" in call["sends"]
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert asked["model"] == "Keysight Technologies 34461A"
        assert asked["firmware"] == "V81.1"
        assert (b.adapter.heard, b.meter.heard) == ([b"*IDN?\n"], ["ID?"])
        log = edited(await client.call_tool("bench_log", {"limit": 200}))["records"]
        at = f"{asks.ADDRESS} {asks.LINK}"
        assert [r["command"] for r in log if r["unit"] == at] == ["*IDN?", "ID?"]


async def test_only_behind_an_adapter_and_as_its_catalog_has_it(tmp_path, monkeypatch):
    check_driver(Named)
    with monkeypatch.context() as patch:
        patch.setattr(Named, "catalog", Keysight34461A.catalog_path())
        with pytest.raises(TypeError, match=r"its catalog's common\.idn is \*IDN\?"):
            async with asks.bench(tmp_path):
                pass
    more = IdentitySequence(question="ID?", opening="CLEAR")
    with pytest.raises(TypeError, match="behind a network adapter, so it must"):
        check_driver(type("More", (Named,), {"identity_sequence": more}))
    by_usb = {
        "model": "by_usb",
        "identity_sequence": QUESTION,
        "reached_by": (Usbtmc(),),
    }
    with pytest.raises(TypeError, match="only an instrument behind a network adapter"):
        check_driver(type("ByUsb", (Keysight34461A,), by_usb))
    asks_id = type("AsksId", (Keysight34461A,), {"identity_sequence": QUESTION})
    del by_usb["identity_sequence"]
    with pytest.raises(TypeError, match="declare its own identity_sequence"):
        check_driver(type("ByUsb", (asks_id,), by_usb))
