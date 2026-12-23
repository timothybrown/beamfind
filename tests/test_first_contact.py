"""Who an instrument is, asked by an ordinary connection.

``BEFORE`` is what each family's link carries when a connection asks, recorded from the
code at 12ba7679. Each line gives the time, what reached the port and the timeout then
in force, so a changed byte, order or wait shows.
"""

from pathlib import Path
from typing import NamedTuple

import pytest

from beamfind.app import App
from beamfind.config import BenchConfig, load_bench
from beamfind.instruments.base import ToolError
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import AmbiguousIO, TransportError
from beamfind.transports.owon_oel import SpoiledReply
from tests.test_generator_grants import SleepingClock
from tests.test_server import running, settle

pytestmark = pytest.mark.anyio

EXAMPLE = load_bench(Path(__file__).resolve().parents[1] / "deploy/bench.example.toml")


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


class Case(NamedTuple):
    unit: str
    change: object  # what is done to the simulated instrument first
    asked: list[str]  # the link until the identity is read or lost
    connection: list[str]  # then an ordinary connection's
    # What setup may send in place of ``connection``, once it can ask, and its failure.
    setup: list[str]
    failure: type[Exception] | None = None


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
        AmbiguousIO,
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
        AmbiguousIO,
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
    "afg, unreadable firmware": Case(
        "afg",
        lambda sim: setattr(sim, "firmware", ""),
        RESYNC,
        ["6.36 close"],
        ["6.36 close"],
        ToolError,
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
        TransportError,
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
        AmbiguousIO,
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
        AmbiguousIO,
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
        SpoiledReply,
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


def bench(tmp_path, clock, unit) -> App:
    """The service with one instrument of the example bench file, simulated."""
    return App(
        BenchConfig(
            units={unit: EXAMPLE.units[unit]},
            state_dir=tmp_path,
        ),
        simulate=True,
        monotonic=clock.monotonic,
        boot=clock.boot,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )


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
