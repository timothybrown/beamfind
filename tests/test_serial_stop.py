"""A supply with a switch for each output at the end of a serial line, whose link clears
itself by silence alone: how a stop gets there after a lost reply."""

from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.catalog.model import Catalog
from beamfind.first_contact import NoFullAnswer, first_contact
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Usbtmc
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.workers import Health, InstrumentWorker
from tests.conftest import FakeClock
from tests.instruments.test_rigol_dp import BENCH
from tests.test_links import CABLE, LINE
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

FRAMING = LineFraming(
    line_ending=b"\n",
    prompts=(),
    clear_byte=None,
    max_line_bytes=80,
    after_reply_s=0.1,
    after_set_s=0.6,
)
OFF = ":OUTPut CH1,OFF"


class OnALine(RigolDP800):
    model = "online"
    reached_by = (Serial(LineTransport),)
    vid = None
    models = tuple(replace(row, pid=None) for row in RigolDP800.models)
    line_framing = FRAMING
    no_class_requests = None
    identity_sequence = IdentitySequence(again_if_silent=True)


class FarEnd:
    """The pretend DP800 at the end of a line. ``deaf`` counts how many more messages with
    this text get no answer and aren't carried out."""

    gone = False

    def __init__(self, sim, clock):
        self.sim, self.clock = sim, clock
        self.heard, self.opened, self.deaf = [], [], {}
        self._line = b""

    def port_opened(self, now):
        self.opened.append(now)
        self.heard.append((now, "opened"))

    def line_settings_match(self, settings):
        return True

    def receive_bytes(self, data, now):
        self._line += data
        while b"\n" in self._line:
            line, _, self._line = self._line.partition(b"\n")
            said = line.decode()
            self.heard.append((now, said))
            if self.deaf.get(said, 0):
                self.deaf[said] -= 1
            else:
                self.sim.handle(line + b"\n")

    def output(self, now, settings):
        data = b""
        while not self.sim.reply_pending() and (part := self.sim.next_transfer(4096)):
            data += part[0]
        return data


@asynccontextmanager
async def bench(tmp_path, monkeypatch, confirmed):
    clock = FakeClock()
    end = FarEnd(SimRigolDP800(clock=clock.monotonic), clock.monotonic)
    end.deaf["*IDN?"] = 1  # to the service's first question of all
    if confirmed:  # as far as the worker is concerned
        monkeypatch.setattr(InstrumentWorker, "unconfirmed", False)
        monkeypatch.setattr(Catalog, "unverified", lambda *asked, **how: None)
    folder = tmp_path / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "online.py").write_text(
        "from tests.test_serial_stop import OnALine\n\n"
        'class DropIn(OnALine):\n    model = "online"\n'
        "    identity_sequence = OnALine.identity_sequence\n"
    )
    cable = "".join(f"{name} = {value!r}\n" for name, value in (CABLE | LINE).items())
    path = tmp_path / "bench.toml"
    entry = BENCH.replace('driver = "rigol_dp800"\n', f'driver = "online"\n{cable}')
    path.write_text(f'state_dir = "{tmp_path / "state"}"\n{entry}')
    app = daemon.build_app(
        path,
        drivers_dir=folder,
        simulate=True,
        sims={"psu": end},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, **arguments):
            result = await client.call_tool(name, arguments)
            await settle(app)
            return result

        yield SimpleNamespace(app=app, end=end, clock=clock, call=call)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("silent", [0, 1, 2])
@pytest.mark.parametrize("stop", ["psu_output_off", "bench_safe"])
async def test_a_stop_after_a_lost_reply_asks_who_it_is_first(
    tmp_path, monkeypatch, confirmed, silent, stop
):
    """On a new connection, and at most twice. If nothing answers, no OFF goes to whatever
    is there, and the result says that the output may be on and how to stop it."""
    async with bench(tmp_path, monkeypatch, confirmed) as b:
        assert not (status := await b.call("psu_status")).is_error, text(status)
        # The first silence, an ordinary one, is dealt with: nothing was opened again.
        assert [line for _, line in b.end.heard[:3]] == ["opened", "*IDN?", "*IDN?"]
        worker = b.app.workers["psu"]
        assert worker.state.health is Health.OK and len(b.end.opened) == 1
        assert worker.unconfirmed is not confirmed
        b.end.sim.panel_output_key("CH1")
        assert b.end.sim.channel("CH1").output
        b.end.deaf[":OUTPut? CH1"] = 1
        assert (await b.call("psu_status")).is_error
        mark, b.end.deaf["*IDN?"] = len(b.end.heard), silent
        stopped = await b.call(stop)
        heard = b.end.heard[mark:]
        said = [line for _, line in heard]
        asked = min(silent + 1, 2)
        assert said[: asked + 1] == ["opened", *["*IDN?"] * asked]
        assert said.count("*IDN?") == asked
        told = f"{text(stopped)} {stopped.structured_content}"
        if silent == 2:
            assert OFF not in said
            assert "unknown and may be on" in told and "power switch" in told
            return
        assert OFF in said and not b.end.sim.channel("CH1").output
        assert worker.state.health is Health.OK
        # It doesn't wait as long as behind a setting.
        assert heard[1][0] - heard[0][0] <= FRAMING.after_reply_s + 0.01


@pytest.mark.parametrize("silent", [0, 1, 2])
def test_setup_asks_once_more_only_if_nothing_came(silent):
    clock = FakeClock()
    end = FarEnd(SimRigolDP800(clock=clock.monotonic), clock.monotonic)
    end.deaf["*IDN?"] = silent
    settings = LineSettings(9600, 8, "none", 1, "none", FRAMING)
    port = partial(
        SimSerialPort, end, settings, clock=clock.monotonic, sleep=clock.sleep
    )
    link = LineTransport(port, settings, clock=clock.monotonic, sleep=clock.sleep)
    logged = []
    ask = partial(
        first_contact,
        [OnALine],
        lambda: link,
        audit=lambda *sent: logged.append(sent),
        clock=clock.monotonic,
    )
    if silent == 2:
        with pytest.raises(NoFullAnswer):
            ask()
    else:
        assert ask().identity.serial == "1234567"
    asked = [line for _, line in end.heard if line != "opened"]
    assert asked == ["*IDN?"] * min(silent + 1, 2)
    assert len(logged) == len(asked)


@pytest.mark.parametrize(
    "changes",
    [
        {"line_framing": replace(FRAMING, clear_byte=b"\x03")},
        {
            "reached_by": (Usbtmc(), Serial(LineTransport)),
            "vid": "1ab1",
            "no_class_requests": "a reason",
        },
    ],
)
def test_only_a_link_with_a_silent_clear_may_ask_again(changes):
    check_driver(OnALine)
    sequence = {"identity_sequence": OnALine.identity_sequence}
    wrong = type("Wrong", (OnALine,), {"model": "wrong", **sequence, **changes})
    with pytest.raises(TypeError, match="again_if_silent only over a serial line"):
        check_driver(wrong)
