"""The whiteboard: what comes on it, what it keeps, what Claude hears, and what a plot says."""

import asyncio
import json
from pathlib import Path
from socket import gethostname

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from benchtop import board, web
from benchtop.board import Board, recording
from benchtop.mcp_server import build as build_tool
from benchtop.settings import Settings
from benchtop.web import Bench, build

SAMPLES = Path(__file__).parents[2] / "tests" / "door" / "samples"
CAPTURE = json.loads((SAMPLES / "capture.json").read_text())
PNG = b"\x89PNG\r\n\x1a\n and more"
SERIES = {"name": "a", "x0": 0, "dx": 0.5, "y": [1, None, 2]}
FILE = {"x_unit": "s", "y_unit": "V", "series": [SERIES]}


def offer(its: Board, upload: str) -> str:
    return asyncio.run(its.show({"title": "T", "text": "", "upload": upload}))


@pytest.mark.parametrize(
    ("upload", "body", "status", "said"),
    [
        ("png", b"GIF89a", 400, "That isn't a PNG."),
        ("jpeg", PNG, 400, "That isn't a JPEG."),
        ("png", PNG + bytes(2_000_000), 413, "more than 2 MB"),
        ("lines", b"[1]", 400, "has no `x_unit`"),
        (
            "lines",
            json.dumps(FILE | {"series": [SERIES | {"dx": None}]}),
            400,
            "no `dx`",
        ),
        ("lines", json.dumps(FILE).replace("2]", "NaN]"), 400, "isn't a number"),
        ("lines", json.dumps(FILE).replace(": 0,", ": 1.8e9,"), 400, "clock time"),
        (
            "lines",
            json.dumps(FILE | {"series": [SERIES | {"y": [None]}]}),
            400,
            "no values",
        ),
    ],
)
def test_an_upload_goes_up_once_and_only_as_what_was_announced(
    tmp_path, monkeypatch, upload, body, status, said
):
    its, body = (
        Board(tmp_path, tmp_path / "no-door"),
        getattr(body, "encode", lambda: body)(),
    )
    good = json.dumps(FILE) if upload == "lines" else board.STARTS[upload]
    with TestClient(build(Bench(tmp_path, Settings(), board=its))) as client:
        client.base_url = "http://192.0.2.7:8137"
        address = f"/board/{offer(its, upload)}"
        for sent in (body, iter([body])):  # with its length given, and without
            answer = client.put(address, content=sent)
            assert (answer.status_code, said in answer.text) == (status, True), (
                answer.text
            )
        assert its.sheets == [] and not list(tmp_path.iterdir())
        assert client.put(address, content=good).status_code == 200
        [entry] = its.sheets
        assert client.put(address, content=good).status_code == 404  # used
        assert client.put("/board/other", content=good).status_code == 404
        late = f"/board/{offer(its, upload)}"
        now = board.time.monotonic()
        monkeypatch.setattr(board.time, "monotonic", lambda: now + 121)
        assert client.put(late, content=good).status_code == 404
        sheet = client.get(f"/board/{entry['id']}").json()
        assert "Made by Claude" in sheet["source"]
        if entry["picture"]:
            image = client.get(f"/board/{entry['id']}/image")
            assert image.content == good
            assert image.headers["content-type"] == f"image/{upload}"


def test_the_newest_fifty_stay_also_over_a_restart(tmp_path):
    its = Board(tmp_path, tmp_path)
    for n in range(53):
        token = offer(its, "png")
        its._offers[token][0]["title"] = str(n)
        asyncio.run(its.take(token, PNG))
    for name, strange in {"1": "not a sheet", "2": "null", "3": "[]"}.items():
        (tmp_path / f"{name:0>13}.json").write_text(strange)
    for kept in (its, Board(tmp_path, tmp_path)):
        assert [s["title"] for s in kept.sheets] == [str(n) for n in range(52, 2, -1)]
    assert (
        len(list(tmp_path.glob("*.png")))
        == len(list(tmp_path.glob("*[0-9].json"))) - 3
        == 50
    )


@pytest.mark.parametrize(
    "case",
    ["no page", "no Beamfind", "refused", "up", "two", "ssh", "ssh, IPv6", "no IPv4"],
)
def test_claude_hears_what_became_of_a_sheet(short_path, monkeypatch, case):
    to = "2001:db8::7" if "IP" in case else "192.0.2.7"
    monkeypatch.setenv("SSH_CONNECTION", f"192.0.2.9 5000 {to} 22")
    own = [{"family": "inet6", "local": "2001:db8::7"}]
    if case != "no IPv4":
        own.append({"family": "inet", "local": "192.0.2.7"})
    lo = [{"family": "inet", "local": "127.0.0.1"}]
    ports = json.dumps([{"addr_info": lo}, {"addr_info": own}])
    (short_path / "ip").write_text(f"#!/bin/sh\necho '{ports}'")
    (short_path / "ip").chmod(0o755)
    monkeypatch.setenv("PATH", f"{short_path}:/usr/bin:/bin")
    its_door, socket = short_path / "door.sock", short_path / "b" / "board.sock"
    sheet = {
        "title": "A spike",
        "text": "",
        "capture": {"id": "c-1", "channels": ["CH1"]},
    }
    wanted = {
        "no page": "benchtop isn't running, so nothing was put up. Ask the user to start",
        "no Beamfind": "Beamfind isn't running, so there's no recording or picture",
        "refused": "Nothing was put up: there's no recording 'c-1' any more",
        "up": 'On the whiteboard: "A spike". Nobody has the page open. It\'s at http://192',
        "two": "Give exactly one of capture, screen and upload.",
        "ssh": "curl -T FILE http://192.0.2.7:8137/board/",
        "ssh, IPv6": "curl -T FILE http://192.0.2.7:8137/board/",
        "no IPv4": f"curl -T FILE http://{gethostname()}:8137/board/",
    }[case]
    if case == "two":
        sheet["screen"] = "scope"
    if "ssh" in case or case == "no IPv4":
        sheet = {"title": "A spike", "text": "", "upload": "png"}

    async def answer(reader, writer):
        asked = json.loads(await reader.readline())
        assert asked == {"ask": "capture", "id": "c-1", "channel": "CH1"}
        gone = {"door": 1, "error": "there's no recording 'c-1' any more"}
        writer.write(
            json.dumps(gone if case == "refused" else CAPTURE).encode() + b"\n"
        )
        writer.close()

    async def hear() -> str:
        servers = []
        bench = Bench(
            its_door,
            Settings(listen="0.0.0.0"),
            board=Board(short_path / "s", its_door),
        )
        if case != "no Beamfind":
            servers.append(await asyncio.start_unix_server(answer, str(its_door)))
        if case != "no page":
            servers.append(await web.listen_to_claude(bench, socket))
        try:
            [said] = (await build_tool(socket).call_tool("board_show", sheet)).content
        except ToolError as e:
            assert case in ("no page", "no Beamfind", "refused", "two")
            assert bench.board.sheets == []
            return str(e)
        finally:
            for server in servers:
                server.close()
        assert len(bench.board.sheets) == (case == "up")
        return said.text

    assert wanted in asyncio.run(hear())


def answer(**more) -> dict:
    return CAPTURE | {"recording_notes": ["It may not be whole."]} | more


def joined(plot: dict) -> list[list[float]]:
    return [run for line in plot["lines"] for run in line["runs"]]


def test_a_plot_says_what_the_recording_says():
    """Its unit and numbers, its notes, and a gap wherever a value is missing."""
    volts = answer(
        times_s=[0, 1e-6, 2e-6, 3e-6, 4e-6], values=[0.0, 0.01, None, None, 0.005]
    )
    volts |= {"notes": ["2 points were at the edge."], "from_s": 0, "to_s": 4e-6}
    wide = dict.fromkeys(("times_s", "values"))
    amps = answer(channel="CH2", unit="A", low=[1, 2, None, 1], high=[3, 2, None, 1])
    amps |= {"low_times_s": [1e-6, 2e-6, None, 4e-6], "from_s": 0, "to_s": 4e-6}
    amps |= {"high_times_s": [0, 2e-6, None, 4e-6], "gaps": [True, False, True, False]}
    amps = {k: v for k, v in amps.items() if k not in wide}
    made = recording({"channels": ["CH1", "CH2"]}, [volts, amps])
    first, second = made["plots"]
    assert (first["y"]["unit"], first["x"]["unit"]) == ("mV", "µs")
    assert [text for _, text in first["y"]["ticks"]] == ["0", "2", "4", "6", "8", "10"]
    assert [text for _, text in first["x"]["ticks"]] == ["0", "1", "2", "3", "4"]
    bottom, top = first["y"]["ticks"][0][0], first["y"]["ticks"][-1][0]
    assert joined(first) == [[0.0, bottom, 0.25, top], [1.0, (bottom + top) / 2]]
    # The high came before the low, and the last column is one point.
    (_, high, _, low), middle, last = joined(second)
    assert high > low and len(middle) == len(last) == 2 and second["y"]["unit"] == "A"
    assert made["notes"] == ["CH1: 2 points were at the edge.", "It may not be whole."]
    # A sensor that died leaves the rest of the time empty.
    died = FILE | {"series": [SERIES | {"dx": 60, "y": [1, 2] + [None] * 98}]}
    [log] = board.lines(json.dumps(died).encode())["plots"]
    assert joined(log)[0][2] < 0.02 and log["x"]["ticks"][-1][1] == "80"
    # Round numbers in the unit that's shown, and they stand where they say.
    hours = board.plot.axis(0.0, 30600.0, "s")
    assert hours["unit"] == "h" and len(hours["ticks"]) == 5
    assert all(abs(at * 8.5 - float(text)) < 1e-3 for at, text in hours["ticks"])
    spike = [0.0] * 5000
    spike[3333], spike[10] = 7.0, None
    runs = [*board.plot.columns(spike, 0.0, 1.0)]
    assert (3333.0, 7.0) in runs[1] and len(runs) == 2
    assert sum(map(len, runs)) <= 2000
    # Also a gap inside one of the columns.
    assert [*board.plot.columns([1, None, 3] * 1000, 0.0, 1.0)][1] == [
        (2.0, 3),
        (3.0, 1),
    ]


def test_digital_lines_end_where_their_changes_do():
    words = answer(channel="digital", lines=["D3", "D0"], shown_to_s=0.002)
    words |= {"cut": False, "from_s": 0.0, "to_s": 0.002}
    words |= {"times_s": [0.0, 0.001, 0.002], "words": [8, 1, 8], "notes": []}
    other = answer(times_s=[0.0, 0.004], values=[1.0, 1.0], from_s=0, to_s=0.004)
    made = recording({"channels": ["CH1", "digital"]}, [other, words])
    [d3], [d0] = (line["runs"] for line in made["plots"][1]["lines"])
    assert [text for _, text in made["plots"][1]["y"]["ticks"]] == ["D3", "D0"]
    assert d3[0::2] == [0.0, 0.25, 0.25, 0.5, 0.5, 0.5]
    assert (
        d3[1] == d3[3] > d3[5] == d3[7] > d0[1 + 4]
    )  # a step down, above the other lane
    assert made["notes"] == ["It may not be whole."]
    made = recording({"channels": ["digital"]}, [words | {"cut": True}])
    assert "drawn as far as 2 ms. After" in made["notes"][0]
    # A level from before the start is drawn from the start on.
    part = recording({"channels": ["digital"]}, [words | {"from_s": 0.0005}])["plots"][
        0
    ]
    assert part["x"]["ticks"][0] == [0.0, "0.5"]
    assert all(run[0] == 0.0 for run in joined(part))
