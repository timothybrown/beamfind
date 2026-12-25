"""An instrument behind a network adapter that is asked who it is with another question than
``*IDN?``, such as Tektronix's ``ID?``: the 34461A's driver with that question, through the
real service, setup and transport."""

import json

import pytest

from beamfind.app import _check_question
from beamfind.catalog.model import load_catalog
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.keysight34461a import Keysight34461A
from beamfind.transports.open import Usbtmc
from tests import test_adapter_asks as asks
from tests.conftest import FakeClock
from tests.test_app_swap import write_bench
from tests.test_setup_tools import edited, served, text

pytestmark = pytest.mark.anyio
WHO = "ID KT/34461A,V81.1,SYS:FV10,GPIB:FV3;"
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
        maker, _, rest = reply.removeprefix("ID ").rstrip(";").partition("/")
        model, _, versions = rest.partition(",")
        if maker != "KT" or not versions:
            return []
        return ["Keysight Technologies", model, "none", versions]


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


async def test_setup_says_the_question_and_sends_that_alone(tmp_path, monkeypatch):
    b = asks.behind_one(FakeClock())
    async with served(asks.installed(write_bench(tmp_path))) as (app, client):
        call = await asks.reachable(monkeypatch, b, app)(client.call_tool)
        assert "ID? goes once to the instrument at link. Nothing" in call["sends"]
        assert "*IDN? once, to whatever answers at this address" in call["sends"]
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert asked["model"] == "Keysight Technologies 34461A"
        assert asked["firmware"] == "V81.1,SYS:FV10,GPIB:FV3"
        assert (b.adapter.heard, b.meter.heard) == ([b"*IDN?\n"], ["ID?"])
        log = edited(await client.call_tool("bench_log", {"limit": 50}))["records"]
        at = f"{asks.ADDRESS} {asks.LINK}"
        assert [r["command"] for r in log if r["unit"] == at] == ["*IDN?", "ID?"]


def test_only_behind_an_adapter_and_as_its_catalog_has_it():
    check_driver(Named)
    _check_question(Named, load_catalog(Named.catalog_path()))
    with pytest.raises(TypeError, match=r"its catalog's common\.idn is ID\?"):
        _check_question(Keysight34461A, load_catalog(Named.catalog_path()))
    by_usb = {
        "model": "by_usb",
        "identity_sequence": QUESTION,
        "reached_by": (Usbtmc(),),
    }
    with pytest.raises(TypeError, match="only an instrument behind a network adapter"):
        check_driver(type("ByUsb", (Keysight34461A,), by_usb))
