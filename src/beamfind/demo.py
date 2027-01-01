"""``beamfind demo``: a simulated bench of five instruments for Claude Code to start.

``demo/.mcp.json`` names it, so Claude Code starts it in the ``demo`` folder and
talks to it over stdin and stdout. A terminal gets directions instead.

**It is the ordinary service and the ordinary bridge, in one process.** The main
thread runs the service with every instrument simulated. A second thread runs the
bridge between stdin and stdout and the service's socket. When the bridge ends
(Claude Code closed stdin) it signals the process, which stops as the service does
under systemd. The tools, their marks, the gates and the journal are the service's
own.

**Nothing real is in reach.** The bench file, the drop-in drivers' folder, the state
folder and the socket are all inside one new temporary folder, given by path. The
environment and the home folder name none of them.

**The folder goes when the demo ends.** Claude Code gives a server half a second to
stop, so a stop waits only ``DRAIN_S`` for a running call. The folder is locked while
its demo runs and holds a ``MARKER`` file, so that nobody else's folder is taken for
a demo's. The next demo removes any that a crash left (``clear_leftovers``).

**The wires** (``_Wires``) carry one simulated instrument's output to another's input
through the simulators' own settings for what is connected to them:
- ``demosupply`` CH1 has the supply simulator's own 10 Ω, and ``demometer`` reads the
  volts across it.
- ``demosupply`` CH2 feeds ``demoload``, and the supply reads the current it draws.
- ``demogen`` CH1 goes to ``demoscope`` CH1. The simulated scope draws only a sine
  around 0 V or a steady voltage, so any other waveform arrives as 0 V. The wiring
  text says so.
"""

import fcntl
import json
import logging
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

import anyio

from beamfind import bridge, daemon
from beamfind.app import App
from beamfind.sim.tek_mso2000 import Signal

log = logging.getLogger(__name__)

PREFIX = "beamfind-demo-"
SOCKET = "mcp.sock"
DOOR = "door.sock"
MARKER = ".made-by-beamfind-demo"
# A Unix socket's path on macOS: 104 bytes with its closing zero.
SOCKET_PATH_MAX = 103
# A folder younger than this may belong to a demo that hasn't locked it yet.
NEW_S = 10.0
DRAIN_S = 0.2
# The bridge starts after the socket exists, and has nothing to reconnect to.
RECONNECT_S = 1.0
WIRES_S = 0.05
EXIT_USAGE = 2

DIRECTIONS = """\
Claude Code starts the demo itself. From the beamfind folder:

  cd demo
  claude

Say yes when it asks about the beamfind-demo server. Then ask:

  What's on the demo bench?"""

BENCH = """\
[units.demosupply]
driver = "keithley2230"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-22

[units.demosupply.limits]
CH1 = { volts = 5.5, amps = 0.6 }
CH2 = { volts = 12, amps = 1 }
CH3 = { volts = 5.5, amps = 0.5 }
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }

[units.demosupply.wiring]
CH1 = "simulated 10 ohm resistor, with demometer's volts across it"
CH2 = "demoload's input (simulated)"
CH3 = "nothing"

[units.demoscope]
driver = "tek_mso2000"
usb_serial = "C000000"
instrument_serial = "C000000"
wiring_date = 2026-12-22

[units.demoscope.wiring]
CH1 = "demogen CH1 (simulated: a sine around 0 V or DC arrives, anything else reads 0 V)"
CH2 = "nothing"
CH3 = "nothing"
CH4 = "nothing"

[units.demometer]
driver = "fluke45"
usb_vid = "0403"
usb_pid = "6001"
usb_serial = "A1B2C3D4"
instrument_serial = "1234567"
baud = 9600
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
current_jack = "none"
wiring_date = 2026-12-22

[units.demometer.wiring]
volts = "across the simulated 10 ohm resistor on demosupply CH1"
current = "nothing"
connector = "simulated USB-serial cable"

[units.demogen]
driver = "tek_afg"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-22

[units.demogen.limits]
CH1 = { high = 2.5, low = -2.5, load = "high_z" }

[units.demogen.wiring]
CH1 = "demoscope CH1 (simulated)"
TRIGGER_OUT = "nothing"

[units.demoload]
driver = "owon_oel"
usb_port = "1-2"
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-22

[units.demoload.limits]
INPUT = { volts = 15, amps = 0.9, watts = 10 }

[units.demoload.wiring]
INPUT = "demosupply CH2 (simulated)"
"""


def run() -> int:
    """Serve the demo on stdin and stdout until the client leaves; the exit code."""
    if sys.stdin.isatty():
        print(DIRECTIONS, file=sys.stderr)
        return EXIT_USAGE
    caught: list[int] = []
    daemon._remember_signals(caught)  # beamfind's main puts its own back
    # A closed terminal also closes stdin, which stops the demo in good order.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    place = _place()
    clear_leftovers(place)
    folder = Path(tempfile.mkdtemp(prefix=PREFIX, dir=place))
    lock = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        (folder / MARKER).touch()
        return _serve(folder, caught)
    finally:
        # The event loop put the default handlers back. Nothing stops the clean-up.
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, signal.SIG_IGN)
        shutil.rmtree(folder, ignore_errors=True)
        os.close(lock)


def _place() -> Path:
    """The temporary folder, or /tmp where a socket's path would be too long."""
    place = Path(tempfile.gettempdir())
    longest = place / f"{PREFIX}{'x' * 8}" / DOOR
    return place if len(os.fsencode(longest)) <= SOCKET_PATH_MAX else Path("/tmp")


def clear_leftovers(place: Path) -> None:
    """Remove the folders of demos that were killed: this account's, with a demo's
    marker, not new, and not locked by a running demo. What can't be checked or
    removed stays."""
    for folder in place.glob(f"{PREFIX}*"):
        with suppress(OSError):
            found = folder.lstat()
            if (
                not stat.S_ISDIR(found.st_mode)
                or found.st_uid != os.getuid()
                or not (folder / MARKER).is_file()
                or time.time() - found.st_mtime < NEW_S
            ):
                continue
            lock = os.open(folder, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(folder, ignore_errors=True)
            finally:
                os.close(lock)


def _serve(folder: Path, caught: list[int]) -> int:
    bench = folder / "bench.toml"
    bench.write_text(f"state_dir = {json.dumps(str(folder / 'state'))}\n\n{BENCH}")
    daemon._configure_logging()
    app = daemon.build_app(bench, drivers_dir=folder / "instruments", simulate=True)
    app.restart = _no_restart
    listener = daemon.bind_socket(folder / SOCKET)
    door = daemon.bind_socket(folder / DOOR)
    try:
        threading.Thread(target=_Wires(app).run, daemon=True).start()
        threading.Thread(target=_relay, args=(folder / SOCKET,), daemon=True).start()
        release = daemon.read_release()
        code = anyio.run(
            daemon._service, app, listener, DRAIN_S, caught, release, False, door
        )
        log.info("the demo ended, and its simulated bench with it: nothing real was on")
        # An output left on, or a start-up cut short, is no fault here.
        return daemon.EXIT_OK if app.unfinished else code
    finally:
        listener.close()
        door.close()


def _relay(path: Path) -> None:
    """The bridge, until the client leaves. Then the service stops."""
    try:
        bridge.main(["--socket", str(path), "--reconnect-limit", str(RECONNECT_S)])
    finally:
        os.kill(os.getpid(), signal.SIGTERM)


async def _no_restart(**_: object) -> dict:
    """bench_restart's answer. The usual one names a command for the real service."""
    return {
        "restarting": False,
        "reasons": [
            (
                "this is the demo, which can't restart itself. Leave Claude Code and"
                " start it again for a fresh demo bench. Bench file changes aren't kept"
            )
        ],
    }


class _Wires:
    """What connects the simulated instruments (module docstring), looked at every
    ``WIRES_S``. An input is set only when what feeds it changes."""

    def __init__(self, app: App) -> None:
        sims = app.sims
        self._supply, self._load = sims["demosupply"], sims["demoload"]
        self._generator, self._scope = sims["demogen"], sims["demoscope"]
        self._meter = sims["demometer"]
        # As from the factory: every channel enabled, so one turn-on lights them all.
        for channel in self._supply.channels:
            self._supply.panel_enable(channel, True)
        self._last: dict[str, object] = {}

    def run(self) -> None:
        try:
            while True:
                self._carry()
                time.sleep(WIRES_S)
        except Exception:
            log.exception("the demo's simulated wires failed: inputs stay as they are")

    def _changed(self, wire: str, value: object) -> bool:
        changed = self._last.get(wire) != value
        self._last[wire] = value
        return changed

    def _carry(self) -> None:
        volts, _ = self._supply.measured("CH1")
        if self._changed("meter", volts):
            self._meter.set_input("volts_dc", volts)
        signal_in = self._generated()
        if self._changed("scope", signal_in):
            self._scope.signals["CH1"] = signal_in
        channel = self._supply.channels["CH2"]
        on = "CH2" in self._supply.live()
        source = (channel.volts, channel.amps) if on else (0.0, 0.0)
        if self._changed("load", source):
            self._load.set_source(*source)
        self._draw(*source)

    def _generated(self) -> Signal:
        out = self._generator.real_output()
        if out.on and not out.noise_add:
            if out.shape == "DC":
                return Signal("dc", out.offset)
            if out.shape == "SIN" and out.offset == 0:
                return Signal("sine", out.signal_vpp / 2, out.frequency)
        return Signal()

    def _draw(self, volts: float, limit: float) -> None:
        """Give the supply's CH2 the resistance that draws what the load draws."""
        load = self._load
        amps = 0.0
        if load.input_on:
            across, amps = load.source.terminal(load.mode, load.settings[load.mode])
        if amps <= 0:
            self._supply.loads.pop("CH2", None)
        else:
            self._supply.loads["CH2"] = (volts if amps < limit else across) / amps
