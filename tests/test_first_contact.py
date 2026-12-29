"""Who an instrument is, asked by an ordinary connection and by setup.

``BEFORE`` is what each family's link carried when only a connection asked, recorded from
the code at 12ba7679. Each line gives the time, what reached the port and the timeout then
in force, so a changed byte, order or wait shows.
"""

import errno
import json
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

import pytest

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.first_contact import (
    AnswerRefused,
    NoFullAnswer,
    NothingSent,
    asks_alike,
    first_contact,
    gentlest,
)
from beamfind.instruments import fluke45
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.tek_afg3000 import TekAFG3000
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports import discovery, owon_oel
from beamfind.transports import open as opening
from beamfind.transports.base import DeadlineExceeded, DeviceGone
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.open import Usbtmc, kinds_of, link_by
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import Health
from tests.conftest import every_family
from tests.test_generator_grants import SleepingClock
from tests.test_server import running, settle

pytestmark = pytest.mark.anyio

EXAMPLE = every_family(Path("/nowhere"))
NODE = DeviceNode(Path("/dev/found"), "1-2", "", "", "")
BAUD = {"meter": 9600, "load": 115200}


def lose_reply(sim):
    """The first ``*IDN?`` never arrives, so no reply comes."""
    name = "handle" if hasattr(sim, "handle") else "receive_bytes"
    take, lost = getattr(sim, name), []

    def receive(data, *now):
        if data.startswith(b"*IDN?") and not lost:
            lost.append(data)
        else:
            take(data, *now)

    setattr(sim, name, receive)


def spoil(times):
    """A fault message runs into the first replies, as the bench saw."""

    def change(sim):
        output, left = sim.output, [b"CH1 Output_Fault_Code 8"] * times

        def spoiled(now, settings):
            data = output(now, settings)
            return left.pop() + data if data and left else data

        sim.output = spoiled

    return change


def serial_reads(serial, model="DMM4020"):
    def change(sim):
        sim.model, sim.serial = model, serial

    return change


def second_error(answer):
    """An error waits from before, behind the one that every power-up leaves. What's read
    after it is ``answer``, or no reply."""

    def change(sim):
        sim.handle(b"NONSENSE\n")
        read, asked = sim._q_error, []

        def reply(unit):
            asked.append(unit)
            return read(unit) if len(asked) <= 2 else answer

        sim._q_error = reply

    return change


class Case(NamedTuple):
    unit: str
    change: object  # what is done to the simulated instrument first
    asked: list[str]  # the link until the identity is read or lost
    connection: list[str]  # then an ordinary connection's
    setup: list[str]  # and setup's, which is all that it sends
    failure: type[Exception] | None = None  # what setup raises
    errors: tuple[str, ...] = ()  # the codes setup found waiting
    emptied: bool = True  # whether it read the list to its end


def error_reads(at, limit, count):
    """``count`` reads of the generator's error list, 10 ms each."""
    lines = []
    for start in (n / 100 for n in range(count)):
        sent = rf"b'SYSTem:ERRor?\n' {limit - start:.2f}"
        lines += [
            f"{at + start:.2f} write {sent}",
            f"{at + start + 0.01:.2f} read 4097 2.00",
        ]
    return lines


RESYNC = [
    "0.00 open",
    "0.10 read_raw 262153 0.10",
    "0.10 request_read 262153 1.00",
    "5.84 read_raw 262153 5.74",
    r"5.84 write b'*IDN?\n' 1.76",
    "5.85 read_raw 262153 0.50",
    r"5.85 write b'*IDN?\n' 1.75",
    "6.35 read_raw 262153 0.50",
    r"6.35 write b'*IDN?\n' 23.65",
    "6.36 read 257 2.00",
]
CTRL_C = [
    "0.00 open",
    "0.05 read 1 0.05",
    r"0.05 write b'\x03'",
]
SPOILED = [
    "0.00 open",
    "0.25 read 1 0.00",
    r"0.25 write b'*IDN?\n'",
    "0.26 read 1 2.00",
    "0.26 read 53 0.00",
    "0.31 read 1 0.05",
    "0.31 read 1 0.00",
    r"0.31 write b'*IDN?\n'",
    "0.32 read 1 2.00",
]
BEFORE = {
    "supply": Case(
        "supply",
        None,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "0.00 read 257 2.00"],
        [r"0.00 write b'SYSTEM:REMOTE\n' 30.00"],
        ["0.00 close"],
    ),
    "supply, no reply": Case(
        "supply",
        lose_reply,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "2.00 read 257 2.00"],
        ["2.00 close"],
        ["2.00 close"],
        NoFullAnswer,
    ),
    "psu": Case(
        "psu",
        None,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "0.21 read 257 2.00"],
        [r"0.21 write b':OUTPut? CH1\n' 30.00"],
        ["0.21 close"],
    ),
    "psu, no reply": Case(
        "psu",
        lose_reply,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "2.00 read 257 2.00"],
        ["2.00 close"],
        ["2.00 close"],
        NoFullAnswer,
    ),
    "scope": Case(
        "scope",
        None,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "0.00 read 257 2.00"],
        [r"0.00 write b'HEADer OFF\n' 30.00"],
        ["0.00 close"],
    ),
    "scope, no reply": Case(
        "scope",
        lose_reply,
        ["0.00 open", r"0.00 write b'*IDN?\n' 30.00", "2.00 read 257 2.00"],
        [
            "2.00 close",
            "4.50 open",  # after its USB device was re-authorized
            r"4.50 write b'*IDN?\n' 30.00",
            "4.50 read 257 2.00",
            r"4.50 write b'HEADer OFF\n' 30.00",
        ],
        ["2.00 close"],
        NoFullAnswer,
    ),
    "afg": Case(
        "afg",
        None,
        RESYNC,
        [
            r"6.36 write b'SYSTem:KLOCk?\n' 23.64",
            "6.37 read 257 2.00",
            r"6.37 write b'MEMory:STATe:RECall:AUTo?\n' 23.63",
            "6.38 read 257 2.00",
            r"6.38 write b'SYSTem:ERRor?\n' 23.62",
            "6.39 read 4097 2.00",
            r"6.39 write b'SYSTem:ERRor?\n' 23.61",
            "6.40 read 4097 2.00",
            r"6.40 write b'SYSTem:ERRor?\n' 23.60",
            "6.41 read 4097 2.00",
            r"6.41 write b'OUTPut1?\n' 30.00",
        ],
        [
            r"6.36 write b'SYSTem:ERRor?\n' 23.64",
            "6.37 read 4097 2.00",
            r"6.37 write b'SYSTem:ERRor?\n' 23.63",
            "6.38 read 4097 2.00",
            r"6.38 write b'SYSTem:ERRor?\n' 23.62",
            "6.39 read 4097 2.00",
            "6.39 close",
        ],
    ),
    "afg, an error waiting": Case(
        "afg",
        lambda sim: sim.handle(b"NONSENSE\n"),
        RESYNC,
        [
            r"6.36 write b'SYSTem:KLOCk?\n' 23.64",
            "6.37 read 257 2.00",
            r"6.37 write b'MEMory:STATe:RECall:AUTo?\n' 23.63",
            "6.38 read 257 2.00",
            *error_reads(6.38, 23.62, 4),
            r"6.42 write b'OUTPut1?\n' 30.00",
        ],
        [*error_reads(6.36, 23.64, 4), "6.40 close"],
        errors=("-113",),  # and never the resync's own -410
    ),
    "afg, an unreadable error": Case(
        "afg",
        second_error("garbled"),
        RESYNC,
        [
            r"6.36 write b'SYSTem:KLOCk?\n' 23.64",
            "6.37 read 257 2.00",
            r"6.37 write b'MEMory:STATe:RECall:AUTo?\n' 23.63",
            "6.38 read 257 2.00",
            *error_reads(6.38, 23.62, 3),
            r"6.41 write b'OUTPut1?\n' 30.00",
        ],
        [*error_reads(6.36, 23.64, 3), "6.39 close"],
        errors=("-113",),
        emptied=False,
    ),
    "afg, silent after an error": Case(
        "afg",
        second_error(None),
        RESYNC,
        [
            r"6.36 write b'SYSTem:KLOCk?\n' 23.64",
            "6.37 read 257 2.00",
            r"6.37 write b'MEMory:STATe:RECall:AUTo?\n' 23.63",
            "6.38 read 257 2.00",
            *error_reads(6.38, 23.62, 3)[:-1],
            "8.40 read 4097 2.00",
        ],
        [*error_reads(6.36, 23.64, 3)[:-1], "8.38 read 4097 2.00", "8.38 close"],
        NoFullAnswer,
        errors=("-113",),
    ),
    "afg, unreadable firmware": Case(
        "afg",
        lambda sim: setattr(sim, "firmware", ""),
        RESYNC,
        ["6.36 close"],
        ["6.36 close"],
        AnswerRefused,
    ),
    "meter": Case(
        "meter",
        None,
        [
            *CTRL_C,
            "0.05 read 4 0.05",
            r"0.05 write b'*IDN?\r\n'",
            "0.05 read 43 0.05",
        ],
        [r"0.05 write b'*ESR?\r\n'"],
        ["0.05 close"],
    ),
    "meter, no prompt": Case(
        "meter",
        lambda sim: sim.mute(True),
        [*CTRL_C, "1.00 read 1 0.95"],
        ["1.00 close"],
        ["1.00 close"],
        NoFullAnswer,
    ),
    "meter, no reply": Case(
        "meter",
        lose_reply,
        [
            *CTRL_C,
            "0.05 read 4 0.05",
            r"0.05 write b'*IDN?\r\n'",
            "2.05 read 1 2.00",
        ],
        [
            "2.10 read 1 0.05",
            r"2.10 write b'\x03'",
            "2.10 read 4 0.05",
            r"2.10 write b'*IDN?\r\n'",
            "2.10 read 43 0.05",
            "2.10 close",
        ],
        ["2.05 close"],
        NoFullAnswer,
    ),
    # One digit more than its label's can't be told from another meter's serial.
    "meter, a long 8808A serial": Case(
        "meter",
        serial_reads("12345678", "8808A"),
        [
            *CTRL_C,
            "0.05 read 4 0.05",
            r"0.05 write b'*IDN?\r\n'",
            "0.05 read 38 0.05",
        ],
        [r"0.05 write b'*ESR?\r\n'"],
        ["0.05 close"],
        AnswerRefused,
    ),
    "meter, no serial set": Case(
        "meter",
        serial_reads("NOT-SET"),
        [
            *CTRL_C,
            "0.05 read 4 0.05",
            r"0.05 write b'*IDN?\r\n'",
            "0.05 read 43 0.05",
        ],
        ["0.05 close"],
        ["0.05 close"],
        AnswerRefused,
    ),
    "load": Case(
        "load",
        None,
        [*SPOILED[:4], "0.26 read 30 0.00"],
        ["0.28 read 1 0.00", r"0.28 write b'SYST:REM\n'"],
        ["0.26 close"],
    ),
    "load, no reply": Case(
        "load",
        lose_reply,
        [*SPOILED[:3], "2.25 read 1 2.00"],
        ["2.25 close"],
        ["2.25 close"],
        NoFullAnswer,
    ),
    "load, spoiled": Case(
        "load",
        spoil(1),
        [*SPOILED, "0.32 read 30 0.00"],
        ["0.34 read 1 0.00", r"0.34 write b'SYST:REM\n'"],
        ["0.32 close"],
    ),
    "load, spoiled twice": Case(
        "load",
        spoil(2),
        [*SPOILED, "0.32 read 53 0.00", "0.37 read 1 0.05"],
        ["0.37 close"],
        ["0.37 close"],
        NoFullAnswer,
    ),
}


@pytest.fixture
def clock():
    return SleepingClock()


@pytest.fixture
def link(monkeypatch, clock):
    """Every call that reaches a simulated port, in ``BEFORE``'s words."""
    lines, start = [], clock.now

    def watch(port, name, timeout):
        call = getattr(port, name)

        def watched(self, *args, **kwargs):
            try:
                return call(self, *args, **kwargs)
            finally:
                shown = [f"{clock.now - start:.2f}", name.strip("_")]
                if name == "__init__":
                    shown[1] = "open"
                elif name != "close":
                    shown += map(repr, args)
                    if (limit := timeout(self)) is not None:
                        shown.append(f"{limit:.2f}")
                lines.append(" ".join(shown))

        monkeypatch.setattr(port, name, watched)

    raw = ("request_read", "read_raw", "read_stb", "clear")
    for name in ("__init__", "write", "read", "close", *raw):
        watch(SimKernelPort, name, lambda port: port.timeout_ms / 1000)
    for name in ("__init__", "read", "close"):
        watch(SimSerialPort, name, lambda port: port.timeout)
    watch(SimSerialPort, "write", lambda port: None)
    return lines


def bench(tmp_path, clock, unit, *, sim=None, **changes) -> App:
    """The service with one instrument of the example bench file, simulated."""
    return App(
        BenchConfig(
            units={unit: EXAMPLE.units[unit].model_copy(update=changes)},
            state_dir=tmp_path,
        ),
        simulate=True,
        sims=None if sim is None else {unit: sim},
        monotonic=clock.monotonic,
        boot=clock.boot,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )


def polls(link):
    link.stb_mode = StbMode.POLL


def clears_another_way(link):
    framing = LineFraming(clear_byte=b"\x04", stream_line=fluke45.stream_line)
    link.settings = replace(link.settings, framing=framing)


def unwritable(link):
    """The port fails as the first write's timeout is set, before the write."""
    open_port = link._open_port

    def opened():
        port = open_port()
        port.set_timeout = failing(OSError(errno.EIO, "no timeout was set"))
        return port

    link._open_port = opened


def failing(error):
    def fail(*_):
        raise error

    return fail


def ask(
    cls,
    sim,
    clock,
    monkeypatch,
    audit=lambda *sent: None,
    alter=None,
    check=lambda: None,
):
    """Setup's first contact with ``sim``, through the family's real transport, on a
    simulated port and clock. ``alter`` changes the transport first, and ``check`` is
    whether the open port is the right device's."""

    def usb(path):
        assert path == NODE.path
        return SimKernelPort(sim, clock=clock.monotonic, sleep=clock.sleep)

    def serial(node, settings, **lines):
        assert node == NODE
        return SimSerialPort(sim, settings, clock=clock.monotonic, sleep=clock.sleep)

    monkeypatch.setattr(discovery, "FdKernelPort", usb)
    monkeypatch.setattr(opening, "open_serial_port", serial)
    monkeypatch.setattr(owon_oel, "open_serial_port", serial)
    settings = None
    if kinds_of(cls) == ("serial",):
        baud = BAUD["load" if cls.model == "owon_oel" else "meter"]
        settings = LineSettings(baud, 8, "none", 1, "none", cls.line_framing)

    def found():
        transport = cls.transport_to(NODE, settings, check)
        transport._clock, transport._sleep = clock.monotonic, clock.sleep
        if cls.model == "tek_mso2000":
            polls(transport)  # barred, it polls no status byte
        if alter is not None:
            alter(transport)
        return transport

    return first_contact((cls,), found, audit=audit, clock=clock.monotonic)


replaced = failing(DeviceGone("another device has its node now"))


@pytest.mark.parametrize("name", BEFORE)
async def test_a_connection_sends_what_it_always_has(name, tmp_path, clock, link):
    case = BEFORE[name]
    app = bench(tmp_path, clock, case.unit)
    if case.change is not None:
        case.change(app.sims[case.unit])
    async with running(app):
        await settle(app)
        expected = case.asked + case.connection
        ended = expected[-1].endswith("close")
        assert (link if ended else link[: len(expected)]) == expected


@pytest.mark.parametrize("name", BEFORE)
def test_setup_sends_the_same_and_nothing_else(
    name, tmp_path, clock, link, monkeypatch
):
    case = BEFORE[name]
    app = bench(tmp_path, clock, case.unit)
    cls, sim = type(app.drivers[case.unit]), app.sims[case.unit]
    if case.change is not None:
        case.change(sim)
    audited, errors = [], ()

    def audit(*sent):
        audited.append(sent)

    if case.failure is not None:
        with pytest.raises(case.failure) as failed:
            ask(cls, sim, clock, monkeypatch, audit)
        if case.failure is AnswerRefused:  # what a request for support may show
            named = (failed.value.maker, failed.value.model, failed.value.firmware)
            row = cls.row_for(*named[:2])
            assert row is not None and sim.serial not in named
            assert failed.value.error_left is (case.unit == "afg")
        else:
            errors = failed.value.errors or ()
    else:
        found = ask(cls, sim, clock, monkeypatch, audit)
        assert (found.errors is not None) is (case.unit == "afg")
        assert (found.unread is None) is case.emptied
        errors = found.errors or ()
        # As it was read, for the entry's own check once there is one.
        checked = app.drivers[case.unit].check_identity(found.reply)
        assert checked == found.identity
    # Also what it had taken out of the list when it had to stop.
    assert tuple(error.partition(",")[0] for error in errors) == case.errors
    assert link == case.asked + case.setup
    # Audited as on a connection: what opening the link sent, and a command or an
    # opening that failed. A ToolError refuses a reply that came.
    assert audited[0][0] == (cls.identity_sequence.opening or "*IDN?")
    _, reply, errors = audited[-1]
    unanswered = case.failure is NoFullAnswer
    assert (reply is None, bool(errors)) == (unanswered, unanswered)
    # And nothing at all to a device that took its place.
    link.clear()
    with pytest.raises(NothingSent, match="another device"):
        ask(cls, sim, clock, monkeypatch, audit, check=replaced)
    assert [line.split()[1] for line in link] == ["open", "close"]


@pytest.mark.parametrize("unit", EXAMPLE.units)
async def test_an_instrument_setup_identified_connects_cleanly(
    unit, tmp_path, clock, monkeypatch
):
    app = bench(tmp_path, clock, unit)
    cls, sim = type(app.drivers[unit]), app.sims[unit]
    if unit == "meter":
        sim.set_extra_serial_digit(4)
    found = ask(cls, sim, clock, monkeypatch)
    # For the DMM4020, the seven digits on its label without the one it added.
    assert found.identity.serial == EXAMPLE.units[unit].instrument_serial
    app = bench(tmp_path, clock, unit, sim=sim, instrument_serial=found.identity.serial)
    async with running(app):
        await settle(app)
        state = app.workers[unit].state
        assert state.health is Health.OK
        assert state.identity == found.identity
        # A resync's leftover interruption (-410), had setup left one, would be here.
        assert not [note for note in state.connection_notes if "-410" in note]
        # Both say when a digit was left out.
        assert found.identity.notes == (
            [fluke45.SERIAL_NOTE] if unit == "meter" else []
        )
        assert set(found.identity.notes) <= set(state.connection_notes)


def another_query(catalog, idn):
    idn.update(header="*OPT?", pattern="*OPT")
    idn["query"]["wire"] = "*OPT?"


def needs_a_value(catalog, idn):
    idn.update(header="X<x>?", pattern="X<x>", infixes={"x": [1, 3]})
    idn["query"]["wire"] = "X{x}?"


def no_error_list(catalog, idn):
    [errors] = [e for e in catalog["entries"] if e["id"] == "system.error"]
    catalog["entries"].remove(errors)


def unverified(catalog, idn):
    catalog["queries_require_verification"] = False
    del idn["query"]["verified_on_bench"]


class Refusal(NamedTuple):
    unit: str
    why: str
    declared: dict | None = None  # what a subclass declares: None for its family's own
    catalog: object = None  # what is done to the subclass's catalog
    alter: object = None  # and to its transport
    sent: tuple[str, ...] = ()


REFUSED = {
    "inherited": Refusal(
        "supply", "declares no identity sequence", {"family_label": "Mine"}
    ),
    "resync not declared": Refusal(
        "afg", "sends AFG resync", {"identity_sequence": IdentitySequence()}
    ),
    "opening that sends nothing": Refusal(
        "supply",
        "sent nothing, but its driver declares a reset",
        {"identity_sequence": IdentitySequence(opening="a reset")},
        sent=("0.00 open", "0.00 close"),
    ),
    "second try not declared": Refusal(
        "load",
        "spoiled the reply",
        {"identity_sequence": IdentitySequence()},
        sent=(*SPOILED[:6], "0.31 close"),
    ),
    "status poll": Refusal("supply", "polls the status byte", alter=polls),
    "another clear": Refusal("meter", "frame its lines", alter=clears_another_way),
    # An error that says nothing was sent is only as good as where it comes from.
    "not written": Refusal(
        "supply",
        "no timeout was set",
        alter=unwritable,
        sent=("0.00 open", "0.00 close"),
    ),
    "too late to read": Refusal(
        "supply",
        "no time to read",
        alter=lambda link: setattr(
            link, "receive", failing(DeadlineExceeded("no time to read"))
        ),
        sent=("0.00 open", r"0.00 write b'*IDN?\n' 30.00", "0.00 close"),
    ),
    "another query": Refusal("supply", r"\*OPT\?", catalog=another_query),
    "not verified": Refusal("supply", "hasn't verified", catalog=unverified),
    "needs a value": Refusal("supply", "infix x", catalog=needs_a_value),
    "no error list": Refusal("afg", "system.error", catalog=no_error_list),
    "no such entry": Refusal(
        "supply",
        "common.idn",
        catalog=lambda catalog, idn: catalog["entries"].remove(idn),
    ),
}


@pytest.mark.parametrize("name", REFUSED)
def test_setup_goes_by_what_the_driver_itself_declares(
    name, tmp_path, clock, link, monkeypatch
):
    case = REFUSED[name]
    app = bench(tmp_path, clock, case.unit)
    family, sim = type(app.drivers[case.unit]), app.sims[case.unit]
    declared = case.declared or {"identity_sequence": family.identity_sequence}
    if case.catalog is not None:
        catalog = json.loads(family.catalog_path().read_text())
        [idn] = [entry for entry in catalog["entries"] if entry["id"] == "common.idn"]
        case.catalog(catalog, idn)
        path = tmp_path / family.catalog_file
        path.write_text(json.dumps(catalog))
        declared |= {"catalog_path": classmethod(lambda cls: path)}
    cls = type("Changed", (family,), declared)
    check_driver(cls)  # it loads, whatever setup makes of it
    if case.unit == "load":
        spoil(1)(sim)
    sent = any(" write " in line for line in case.sent)
    with pytest.raises(NoFullAnswer if sent else NothingSent, match=case.why):
        ask(cls, sim, clock, monkeypatch, alter=case.alter)
    assert link == list(case.sent)


def test_drivers_that_reach_it_over_other_links_do_not_ask_alike():
    """The first one's link would be opened for all of them, resync included."""

    class Plain(TekAFG3000):
        identity_sequence = IdentitySequence()

    class Resyncing(Plain):
        identity_sequence = IdentitySequence()
        reached_by = (Usbtmc(TekAFGTransport),)

    class Same(Plain):
        identity_sequence = IdentitySequence()

    class Small(Plain):  # which only says how much to ask for at once
        identity_sequence = IdentitySequence()
        reached_by = (replace(link_by(Plain, "usbtmc"), max_request=48),)

    assert asks_alike([Plain, Same]) and not asks_alike([Plain, Resyncing])
    assert asks_alike([Plain, Small]) and gentlest([Plain, Small]) is Small
