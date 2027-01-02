"""The web server: who gets in, the page's files, and the Stop."""

import asyncio
import json
import re

import pytest
from starlette.testclient import TestClient

from benchtop import web
from benchtop.settings import Settings
from benchtop.web import Bench, build, refusal

ADDRESS = "http://192.0.2.7:8137"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "GIVE_UP_S", 0.2)  # the server waits for a stop as it ends
    bench = Bench(tmp_path / "door.sock", Settings(names=["labtop"]))
    with TestClient(build(bench), base_url=ADDRESS) as client:
        client.bench = bench
        yield client


@pytest.mark.parametrize(
    "origin", [None, "null", "http://evil.example", "http://192.0.2.7:9000"]
)
def test_a_post_from_another_page_is_refused(client, origin):
    headers = {} if origin is None else {"Origin": origin}
    assert client.post("/stop", headers=headers).status_code == 403
    assert client.bench.stop is None
    assert client.post("/stop", headers={"Origin": ADDRESS}).status_code == 202
    assert client.bench.stop["state"] == "waiting"
    assert client.post("/read", headers=headers).status_code == 403
    # An upload may come from no page at all, but not from another one.
    assert client.put("/stop", headers=headers).status_code == 403
    wanted = 404 if origin is None else 403
    assert client.put("/board/x", headers=headers).status_code == wanted


def test_a_name_that_is_not_listed_is_refused_with_what_to_add(client):
    names = {"localhost", "labtop"}
    for host in ("192.0.2.7:8137", "[2001:db8::1]:8137", "labtop:8137", "LABTOP."):
        assert refusal("GET", host, None, names) is None, host
    for host in (
        "",
        "[::1",
        "evil.example",
        "labtop.evil.example",
        "192.0.2.7.evil.example",
    ):
        assert refusal("GET", host, None, names), host
    answer = client.get("/", headers={"Host": "labtop.example.ts.net:8137"})
    assert answer.status_code == 403
    assert "'labtop.example.ts.net'" in answer.text and "`names`" in answer.text


def test_the_page_fetches_nothing_from_elsewhere_and_puts_words_in_as_text(client):
    for name in web.FILES:
        answer = client.get(f"/{name}")
        assert answer.status_code == 200, name
        if name.startswith("fonts/"):
            continue
        hosts = {*re.findall(r"(?:https?:)?//([\w.-]+\.\w+)", answer.text)}
        assert hosts <= {"www.w3.org"}, name  # the icon's own namespace
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacent|document\.write", answer.text
        )
    assert client.get("/../web.py").status_code == 404


NO_REPORT = {"door": 1, "again": False}
CUT_OFF = {"door": 1, "again": True, "instruments": {}}
WHOLE = {"door": 1, "again": False, "instruments": {}}


async def _stop_through(path, answers, press_at=None) -> tuple[Bench, list, int]:
    """A door that's away first, and then gives each of ``answers``, None for hanging up."""
    asked, started, servers = [], 0, []

    async def answer(reader, writer):
        if json.loads(await reader.readline())["ask"] == "stop":
            asked.append((bench.rows()["room"]["headline"], bench.stop["state"]))
            if len(asked) == press_at:
                bench.press_stop()
            if said := answers[len(asked) - 1]:
                writer.write(json.dumps(said).encode() + b"\n")
        writer.close()

    async def start() -> None:
        nonlocal started
        started += 1
        servers.append(await asyncio.start_unix_server(answer, str(path / "door.sock")))

    bench = Bench(path / "door.sock", Settings(), start)
    bench.press_stop()
    await asyncio.wait_for(bench.finish_stop(), 5)
    servers[0].close()
    return bench, asked, started


@pytest.mark.parametrize(
    ("answers", "press_at"),
    [
        ([None, CUT_OFF, WHOLE], None),
        ([NO_REPORT, WHOLE], None),
        ([WHOLE, WHOLE], 1),  # pressed again while the first was on its way
    ],
)
def test_a_stop_is_sent_again_until_a_whole_answer_comes(
    short_path, monkeypatch, answers, press_at
):
    """Beamfind is started if it isn't there. Nothing counts as known meanwhile."""
    monkeypatch.setattr(web, "AGAIN_S", 0.01)
    monkeypatch.setattr(web, "VIEW_S", 0.5)
    bench, asked, started = asyncio.run(_stop_through(short_path, answers, press_at))
    assert asked == [("Unknown", "waiting")] * len(answers) and started == 1
    assert bench.stop["state"] == "done"


@pytest.mark.parametrize("end", ["time", "nobody watches", "a press", "a stop", None])
def test_a_press_reads_again_and_again_until_it_ends(short_path, monkeypatch, end):
    """Without a door it says that nothing began."""
    monkeypatch.setattr(web, "READ_S", 0.02)
    monkeypatch.setattr(web, "READING_S", 0.1 if end == "time" else 60)
    monkeypatch.setattr(web, "GIVE_UP_S", 0.1)
    asked = []

    async def answer(reader, writer):
        ask = json.loads(await reader.readline())
        if ask["ask"] == "read_now":
            asked.append(ask.get("repeat", False))
            said = {"door": 1, "instruments": {"load": {"why": "takes_panel"}}}
            writer.write(json.dumps(said).encode() + b"\n")
        writer.close()

    async def play() -> None:
        path = short_path / "door.sock"
        server = end and await asyncio.start_unix_server(answer, str(path))
        bench = Bench(path, Settings())
        bench.watching = 1
        bench.press_read()
        bench.end_reading()  # before it has begun
        assert bench.rows()["read"] == "Read now"
        bench.press_read()
        bench.press_read()  # on another page at the same time
        assert bench.rows()["reading"]
        await asyncio.sleep(0.05)
        if end is None:
            assert bench.rows()["bar"]["said"][0] == web.NOT_READING
            old = '{"door": 1, "error": "ask with one line"}\n'

            async def refuses(reader, writer):
                writer.write(old.encode())
                writer.close()

            server = await asyncio.start_unix_server(refuses, str(path))
            bench.press_read()
            await asyncio.sleep(0.05)
            assert bench.rows()["bar"]["said"][0] == web.CANNOT_READ
            server.close()
            return
        ends = {"a press": bench.end_reading, "a stop": bench.press_stop}
        if end == "nobody watches":
            bench.watching = 0
        ends.get(end, lambda: None)()
        await asyncio.sleep(0.1)
        so_far = len(asked)
        await asyncio.sleep(0.06)
        assert len(asked) == so_far >= 2 and bench.rows()["read"] == "Read now"
        assert asked == [False] + [True] * (so_far - 1)
        server.close()

    asyncio.run(play())


def test_a_strange_view_says_that_nothing_is_known(tmp_path):
    bench = Bench(tmp_path / "door.sock", Settings())
    bench.view = {"door": 1, "time": 1.0, "bench": {}}
    assert bench.rows()["bar"]["mood"] == "lost"
