"""Binary setters through the same worker, transport and journal as text sets."""

import hashlib

import pytest
import test_workers as workers
from pydantic import ValidationError

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import parse
from beamfind.command_tools import classify
from beamfind.transports.base import AmbiguousIO, TransportError
from beamfind.workers import Refused

pytestmark = pytest.mark.anyio
make_bench = workers.make_bench

UPLOAD = {
    "id": "upload",
    "header": "DATA:LOAD",
    "page": "test",
    "group": "Data",
    "description": "Load a block.",
    "pattern": "DATA:LOAD",
    "set": {
        "wire": "DATA:LOAD",
        "effect": "CONFIGURE",
        "block_arg": True,
        "args": [{"name": "target", "type": "enum", "values": ["EDITor"]}],
        "internal": "use <unit>_arb_load",
    },
}
ARGS = {"target": "edit"}
DATA = b"private\xff\x00;\n?"
MESSAGE = b"DATA:LOAD EDITOR,#212" + DATA


def block_bench(make_bench):
    catalog = workers.answer_catalog([*workers.ANSWER_ENTRIES, UPLOAD])
    return workers.scripted_bench(make_bench, {}, catalog)


def upload(ctx):
    ctx.send_block("upload", DATA, ARGS)


async def test_send_block_refuses_a_read_only_sequence(make_bench):
    bench, device, _ = block_bench(make_bench)
    with pytest.raises(Refused, match="read-only"):
        await bench.run(upload, writes=False)
    assert not device.received


@pytest.mark.parametrize("short", [False, True])
async def test_send_block_counts_as_a_write_even_when_ambiguous(make_bench, short):
    bench, device, clock = block_bench(make_bench)
    sent = []

    def sequence(ctx):
        sent.append(clock.wall())
        if short:
            ctx.transport._port.short_write_next = len(MESSAGE) - 1
        try:
            upload(ctx)
        except AmbiguousIO:
            assert ctx.transport.poisoned
            with pytest.raises(TransportError, match="recovery"):
                ctx.send("system.local")
            with pytest.raises(TransportError, match="recovery"):
                upload(ctx)
            raise
        finally:
            clock.sleep(1)

    if short:
        with pytest.raises(AmbiguousIO, match="short write"):
            await bench.run(sequence)
    else:
        await bench.run(sequence)
    assert device.received == [MESSAGE[:-1] if short else MESSAGE]
    assert bench.calls_to("finished") == [("finished", workers.TOKEN_A, "supply", True)]
    assert bench.stimuli == [("test call", sent[0])]


async def test_a_block_form_goes_out_only_through_send_block(make_bench):
    for change in ({"internal": None}, {"reply": "binary"}, {"reply": "prompt"}):
        with pytest.raises(ValidationError, match="block"):
            Form.model_validate(UPLOAD["set"] | change)
    raw = next(e["set"] for e in workers.ANSWER_ENTRIES if e["id"] == "setup.restore")
    with pytest.raises(ValidationError, match="block"):
        Form.model_validate(raw | {"block_arg": True})

    bench, device, _ = block_bench(make_bench)
    parsed = parse(bench.catalog, "data:load edit")
    form = parsed.form
    assert classify(bench.catalog, parsed.entry, "set", form) == (
        "internal",
        "use <unit>_arb_load",
        None,
    )
    with pytest.raises(Refused, match="send_block"):
        await bench.run(lambda ctx: ctx.send("upload", ARGS))
    with pytest.raises(Refused, match="supply_arb_load"):
        await bench.run(lambda ctx: ctx.direct(parsed))
    form.internal = None
    with pytest.raises(Refused, match="block"):
        await bench.run(lambda ctx: ctx.direct(parsed))
    form.internal = UPLOAD["set"]["internal"]
    with pytest.raises(Refused, match="block"):
        await bench.run(lambda ctx: ctx.send_block("system.local", DATA))
    with pytest.raises(Refused, match="target"):
        await bench.run(lambda ctx: ctx.send_block("upload", DATA, {"target": "bad"}))
    assert not device.received
    assert not any(call[-1] for call in bench.calls_to("finished"))

    checked = []
    bench.driver.hooks["check_wire"] = lambda f, args: checked.append((f, args))
    bench.driver.hooks["before_write"] = lambda ctx, f: checked.append(f)
    await bench.run(upload)
    assert checked == [(form, ARGS), form]
    assert device.received == [MESSAGE]


@pytest.mark.parametrize("short", [False, True])
async def test_an_upload_audits_its_header_length_and_hash(make_bench, short):
    bench, _, _ = block_bench(make_bench)

    def sequence(ctx):
        with ctx.report_writes_on_error():
            if short:
                ctx.transport._port.short_write_next = len(MESSAGE) - 1
            upload(ctx)
            raise Refused("later failure")

    with pytest.raises(AmbiguousIO if short else Refused) as failure:
        await bench.run(sequence)
    [record] = bench.commands()
    text = record["command"]
    assert text.startswith("DATA:LOAD EDITOR")
    assert f"{len(DATA)} bytes" in text and hashlib.sha256(DATA).hexdigest() in text
    assert record["reply"] is None and bool(record["errors"]) is short
    assert "private" not in repr(bench.journal.recent_audit(100))
    assert "private" not in str(failure.value) + str(failure.value.__notes__)
