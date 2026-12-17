"""Session A of Plan 1.2: what series and parallel do on a Keithley 2230, run by a
person at the bench. It answers the questions the series and parallel design rests
on, before any of it is built:

- **A2, the combine forms:** whether ``INSTRUMENT:COMBINE:SERIES``, ``:PARALLEL``
  and ``:OFF`` work in their full forms, and what each moves (setpoints, enables,
  caps). The manual's short-form example wedged the 2230, so nothing else uses
  them until this has run.
- **A1, what takes the 2230 out of SERIES:** master ``OUTPUT OFF``, CH3's
  turn-off, CH1's ``CHANNEL:OUTPUT OFF`` and ``OUTPUT:ENABLE 0`` alone, and each
  other command the design sends to CH1 while combined. Each is followed by about
  10 s of ``INSTRUMENT:COMBINE?`` polls.
- **A3, setpoints and the cap in a mode:** whether CH1 takes a series voltage above
  30 V and a parallel current above 1.5 A, and whether a cap on CH1 binds the
  combined voltage.
- **A4, one live check** (only after the person types ``yes``): SERIES at 2 V and
  0.1 A into the bench's load, CH3 disabled, CH1's timer at 10 s. At about 3 s
  CH1 is set to 2.5 V. It shows whether the pair goes live with CH1 enabled,
  whether CH1's setpoint is the total (the load reads about 2 V, not 4 V),
  whether a live setpoint change keeps the mode, and whether CH1's timer ends the
  whole pair.
- **A5, put back:** the setpoints, caps, timers and enables it read at the start,
  then independent mode (or SERIES with ``--end-series``), the selection, and
  local.

    uv run python -m tools.combine_probe_2230 --dry-run
    uv run python -m tools.combine_probe_2230 [--config PATH] [--unit NAME] \\
        [--skip-live] [--end-series] [--keep-serials] [--report PATH]

**Which supply.** As ``tools/probe_2230.py``: the unit comes from the bench file
(``--config``, default the service's; ``--unit``, default its only Keithley unit),
and ``*IDN?`` must match it. Only a three-channel 2230 is accepted. Stop the
Beamfind service first: the script opens the supply itself.

**Safety.**
- It starts only with ``*IDN?`` matching, ``OUTPUT?`` reading ``0``, every channel
  measuring below ``PROBE_OFF_VOLTS``, and the supply independent
  (``INSTRUMENT:COMBINE?`` reading ``NONE``).
- Everything it sends is one fixed wire. A write goes out only if the step
  allows that exact text just before it. The queries are the bench-verified forms
  of the catalog.
- Outside A4 the master stays off. Every combine, enable and setpoint write is
  sent only after ``OUTPUT?`` has read ``0`` and every channel has measured off in
  the same step. Any ``OUTPUT?`` other than ``0`` there turns the outputs off and
  stops the run.
- A4 goes live only if A1 showed each command it sends keeping SERIES, and CH2's
  setpoints are bounded to A4's first, in case SERIES drops while live. It sends
  ``OUTPUT ON`` only after the person types ``yes`` at its prompt (Ctrl-C there is
  a no), and only if the master, the measurements, the mode and CH1's settings
  read as set just before it, with nothing written since. That is the bench
  person's own go, not a Beamfind approval. The script turns the outputs off itself
  if they're still on 12 s after ``OUTPUT ON``, if any channel reads above
  ``LIVE_CEILING_V``, if the mode changes, or if any reply fails.
- A stop, a fault, Ctrl-C, a hang-up or a kill ends with the supply cleared and the
  outputs turned off if they might be on, then ``SYSTEM:LOCAL`` where that's safe.
  After a stop with the outputs read off, it puts the start settings back. The
  stop action for the person at the bench is printed before A4. Run it in tmux, so
  a dropped ssh link doesn't end it.
"""

import argparse
import json
import signal
import sys
import termios
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from beamfind.catalog.model import Catalog, load_catalog
from beamfind.catalog.scpi import _decimal
from beamfind.config import ConfigError, load_bench
from beamfind.instruments.keithley2230 import LAYOUT_2230, layout_for
from beamfind.transports.base import Transport, TransportError
from beamfind.transports.discovery import (
    DiscoveryError,
    find_usbtmc,
    interface_caps,
    open_usbtmc,
)
from beamfind.transports.usbtmc import StbMode
from tools import probe_2230 as probe

CHANNELS = LAYOUT_2230.channels
COMBINE = {
    "SERIES": "INSTRUMENT:COMBINE:SERIES",
    "PARALLEL": "INSTRUMENT:COMBINE:PARALLEL",
    "NONE": "INSTRUMENT:COMBINE:OFF",
}
# INSTRUMENT:COMBINE? reads Series, Parallel or NONE (bench, 2026-12-11).
MODE_READS = {"SERIES": "Series", "PARALLEL": "Parallel", "NONE": "NONE"}
POLL_S = 10.0  # how long each A1 action's mode is polled
POLL_EVERY_S = 1.0
# A4: the live check's values, and when the script turns the outputs off itself.
LIVE_VOLTS, LIVE_AMPS, LIVE_CHANGE_VOLTS = 2.0, 0.1, 2.5
LIVE_TIMER_S = 10.0
LIVE_CHANGE_AT_S = 3.0
LIVE_GIVE_UP_S = 12.0
LIVE_CEILING_V = 6.0  # any channel above this in A4 turns the outputs off at once
LIVE_SETTINGS = {
    "volts": LIVE_VOLTS,
    "amps": LIVE_AMPS,
    "timer": 1,
    "delay": LIVE_TIMER_S,
    "enable": 1,
}
# A4 goes live only if A1 showed each of the commands it sends keeping SERIES.
A4_SENDS = (
    "CH3 OUTPUT:ENABLE 0",
    "CH1 INSTRUMENT:SELECT",
    "CH1 OUTPUT:ENABLE 1",
    "CH1 OUTPUT:TIMER:DELAY",
    "CH1 OUTPUT:TIMER",
    "CH1 VOLTAGE",
    "CH1 CURRENT",
)
STOP_ACTION = (
    "To stop the outputs at the panel: if the display shows REM, press Menu first,"
    " which returns it to local; then press Output once, only if a channel shows"
    " readings rather than OFF. If you aren't sure what's on, use the power switch."
)


def _query(catalog: Catalog, entry_id: str, channel: str | None = None) -> str:
    """A bench-verified query's wire, from the catalog."""
    form = catalog.entry(entry_id).query
    assert form is not None and form.verified_on_bench, entry_id
    return form.wire if channel is None else f"{form.wire} {channel}"


def _set(catalog: Catalog, entry_id: str, value: Any = None) -> str:
    """A set form's wire with ``value`` as the driver renders it. The range isn't
    checked here: A3 writes values above the catalog's independent-mode maximum on
    purpose."""
    form = catalog.entry(entry_id).set
    assert form is not None, entry_id
    if value is None:
        return form.wire
    if isinstance(value, bool):
        return f"{form.wire} {'ON' if value else 'OFF'}"
    if isinstance(value, int):
        return f"{form.wire} {value}"
    return f"{form.wire} {_decimal(float(value))}"


def _reads(reply: str | None, value: float) -> bool:
    """Whether a setting's reply reads as ``value``."""
    try:
        return reply is not None and abs(float(reply) - value) < 1e-6
    except ValueError:
        return False


class _NotStarted(Exception):
    """A4 can't go live; the run goes on to A5."""


class _CombineRun(probe._Run):
    def __init__(
        self,
        transport: Transport,
        caps: dict,
        report: Callable[[dict], None],
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        catalog: Catalog,
        identity: probe.Identity,
        result: dict | None,
        *,
        redact: probe._SerialRedactor,
        confirm: Callable[[str], bool],
        say: Callable[[str], None],
        live: bool,
        end_mode: str,
    ):
        super().__init__(
            transport,
            caps,
            report,
            clock,
            sleep,
            catalog,
            identity,
            result,
            redact=redact,
        )
        self.confirm = confirm
        self.say = say
        self.live_wanted = live
        self.end_mode = end_mode
        self.permit: str | None = None  # the one write the current step allows
        self.go_given = False
        c = catalog
        self.q = {
            "volts": _query(c, "source.voltage"),
            "amps": _query(c, "source.current"),
            "enable": _query(c, "output.enable"),
            "channel_output": _query(c, "channel.output"),
            "cap": _query(c, "voltage.limit"),
            "cap_on": _query(c, "voltage.limit.state"),
            "timer": _query(c, "output.timer"),
            "delay": _query(c, "output.timer.delay"),
        }
        self.series_q = _query(c, "output.series")
        self.parallel_q = _query(c, "output.parallel")
        self.current_all = _query(c, "measure.current", "ALL")
        self.queries = {
            probe.IDN_Q,
            probe.OUTPUT_Q,
            probe.ERROR_Q,
            probe.SELECT_Q,
            probe.COMBINE_Q,
            probe.MEASURE_ALL,
            self.current_all,
            self.series_q,
            self.parallel_q,
            *self.q.values(),
        }
        self.always = {
            probe.REMOTE,
            probe.LOCAL,
            probe.OUTPUT_OFF,
            *(probe.select(ch) for ch in CHANNELS),
        }
        self.result |= {"start": None, "steps": [], "end": None, "live": None}

    # Sending: fixed wires only.

    def _refusal(self, wire: str) -> str | None:
        if (refusal := probe._shape_refusal(wire)) is not None:
            return refusal
        if wire in self.queries or wire in self.always:
            return None
        if wire != self.permit:
            return "not the write this step allows"
        if wire == "OUTPUT ON" and not self.go_given:
            return "OUTPUT ON only after the person at the bench typed yes"
        return None

    def _send(self, wire: str) -> None:
        try:
            super()._send(wire)
        finally:
            if wire == self.permit:
                self.permit = None

    def _write(self, wire: str) -> list[str]:
        """Send one allowed write and drain the errors it queued."""
        self.permit = wire
        self._send(wire)
        if wire in COMBINE.values():  # what's selectable depends on the mode
            self.selected = None
            self.bad_channels.clear()
        return self._drain(wire)

    # Reading

    def _ask_line(self, wire: str, contract=probe.LINE) -> str:
        try:
            return self._ask(wire, contract).strip()
        except probe._BadReply as error:
            return f"<{error}>"

    def _mode(self) -> str:
        return self._ask_line(probe.COMBINE_Q)

    def _combined(self, reply: str) -> bool:
        return reply.upper() != "NONE"

    def _channel(self, channel: str) -> dict[str, str]:
        try:
            self._select(channel)
        except probe._Skip as skip:
            return {"skipped": str(skip)}
        return {name: self._ask_line(wire) for name, wire in self.q.items()}

    def _state(self, tag: str) -> dict[str, Any]:
        """Everything, read with the outputs off: the master (an alarm unless 0),
        the mode, the measurements, and each selectable channel's settings."""
        output, volts = self._confirm_off(tag)
        state: dict[str, Any] = {
            "tag": tag,
            "master": output.strip(),
            "volts": volts,
            "amps": self._ask_line(self.current_all, probe.MEASURE_LINE),
            "mode": self._mode(),
            "series": self._ask_line(self.series_q),
            "parallel": self._ask_line(self.parallel_q),
            "channels": {},
        }
        for channel in CHANNELS:
            if channel == "CH2" and self._combined(state["mode"]):
                state["channels"][channel] = {
                    "skipped": "not selectable while combined"
                }
                continue
            state["channels"][channel] = self._channel(channel)
        state["errors"] = self._drain(tag)
        self._emit("state", **state)
        return state

    def _poll_mode(self, seconds: float) -> list[tuple[float, str]]:
        start = self.clock()
        polls = []
        while True:
            polls.append((round(self.clock() - start, 2), self._mode()))
            if self.clock() - start >= seconds:
                return polls
            self.sleep(POLL_EVERY_S)

    def _step(self, name: str, **fields: Any) -> dict[str, Any]:
        record = {"step": name, **fields}
        self.result["steps"].append(record)
        self._emit("step", **record)
        return record

    # The steps

    def _steps(self) -> None:
        start = self.result["start"] = self._state("start")
        if start["mode"] != "NONE":
            raise probe._Stop(
                f"{probe.COMBINE_Q} read {start['mode']!r} at the start: set the panel"
                " to independent outputs (Menu, Combine, Off) and run it again"
            )
        self._forms()
        self._drops()
        self._in_mode()
        if self.live_wanted:
            self._live()
        else:
            self._step("A4", outcome="skipped: --skip-live")
        self._put_back(start)

    def _enter(self, mode: str, why: str) -> dict[str, Any]:
        """Send one combine form with the outputs read off just before; its errors,
        its mode polls (3 s) and the state after."""
        self._confirm_off(f"before {COMBINE[mode]}")
        errors = self._write(COMBINE[mode])
        polls = self._poll_mode(3.0)
        after = self._state(f"after {COMBINE[mode]}")
        return self._step(
            why,
            wire=COMBINE[mode],
            errors=errors,
            polls=polls,
            entered=after["mode"] == MODE_READS[mode],
            after=after,
        )

    def _ensure(self, mode: str, why: str) -> None:
        if self._mode() != MODE_READS[mode]:
            record = self._enter(mode, why)
            if not record["entered"]:
                raise probe._Stop(
                    f"{COMBINE[mode]} left {probe.COMBINE_Q} reading"
                    f" {record['after']['mode']!r}"
                )

    def _forms(self) -> None:
        """A2: each combine form in its full form, outputs off."""
        for mode in ("SERIES", "NONE", "PARALLEL", "NONE"):
            record = self._enter(mode, f"A2 {mode}")
            if not record["entered"]:
                raise probe._Stop(
                    f"{COMBINE[mode]} left {probe.COMBINE_Q} reading"
                    f" {record['after']['mode']!r}: the rest needs it to work"
                )

    def _drops(self) -> None:
        """A1: in SERIES, each command alone, then about 10 s of mode polls. Values
        written are the ones just read, so nothing changes but the mode, if that."""
        self._ensure("SERIES", "A1 enter SERIES")
        ch1 = self._channel("CH1")
        actions: list[tuple[str, str | None, Callable[[], str]]] = [
            ("master OUTPUT OFF", None, lambda: probe.OUTPUT_OFF),
            (
                "CH3 CHANNEL:OUTPUT OFF",
                "CH3",
                lambda: _set(self.catalog, "channel.output", False),
            ),
            (
                "CH3 OUTPUT:ENABLE 0",
                "CH3",
                lambda: _set(self.catalog, "output.enable", 0),
            ),
            (
                "CH1 CHANNEL:OUTPUT OFF",
                "CH1",
                lambda: _set(self.catalog, "channel.output", False),
            ),
            (
                "CH1 OUTPUT:ENABLE 0",
                "CH1",
                lambda: _set(self.catalog, "output.enable", 0),
            ),
            ("CH1 INSTRUMENT:SELECT", None, lambda: probe.select("CH1")),
            (
                "CH1 OUTPUT:ENABLE 1",
                "CH1",
                lambda: _set(self.catalog, "output.enable", 1),
            ),
            (
                "CH1 OUTPUT:TIMER:DELAY",
                "CH1",
                lambda: _set(self.catalog, "output.timer.delay", float(ch1["delay"])),
            ),
            (
                "CH1 OUTPUT:TIMER",
                "CH1",
                lambda: _set(self.catalog, "output.timer", ch1["timer"] == "1"),
            ),
            (
                "CH1 VOLTAGE",
                "CH1",
                lambda: _set(self.catalog, "source.voltage", float(ch1["volts"])),
            ),
            (
                "CH1 CURRENT",
                "CH1",
                lambda: _set(self.catalog, "source.current", float(ch1["amps"])),
            ),
        ]
        for name, channel, wire_of in actions:
            self._ensure("SERIES", f"A1 re-enter SERIES before {name}")
            self._confirm_off(f"before {name}")
            if channel is not None:
                try:
                    self._select(channel)
                except probe._Skip as skip:
                    self._step(f"A1 {name}", outcome=f"skipped: {skip}")
                    continue
            wire = wire_of()
            errors = self._write(wire)
            polls = self._poll_mode(POLL_S)
            _, volts = self._confirm_off(f"after {name}")
            self._step(
                f"A1 {name}",
                wire=wire,
                channel=channel,
                errors=errors,
                polls=polls,
                kept_series=all(reply == "Series" for _, reply in polls),
                volts_after=volts,
            )

    def _try(self, name: str, channel: str, wire: str) -> dict[str, Any]:
        """A3: one write in a mode, outputs off, and what each setting reads after."""
        self._confirm_off(f"before {name}")
        self._select(channel)
        errors = self._write(wire)
        after = {
            k: self._ask_line(self.q[k]) for k in ("volts", "amps", "cap", "cap_on")
        }
        return self._step(
            f"A3 {name}", wire=wire, errors=errors, after=after, mode=self._mode()
        )

    def _in_mode(self) -> None:
        """A3: setpoints above an independent channel's rating, and the cap."""
        c = self.catalog
        self._ensure("SERIES", "A3 enter SERIES")
        ch1 = self._channel("CH1")
        self._try("series VOLTAGE 40", "CH1", _set(c, "source.voltage", 40.0))
        self._try("series CURRENT 1.6", "CH1", _set(c, "source.current", 1.6))
        self._try("series cap 45", "CH1", _set(c, "voltage.limit", 45.0))
        self._try("series cap on", "CH1", _set(c, "voltage.limit.state", True))
        self._try(
            "series VOLTAGE 50 over the cap", "CH1", _set(c, "source.voltage", 50.0)
        )
        self._try("series cap off", "CH1", _set(c, "voltage.limit.state", False))
        self._try(
            "series VOLTAGE back", "CH1", _set(c, "source.voltage", float(ch1["volts"]))
        )
        self._try(
            "series CURRENT back", "CH1", _set(c, "source.current", float(ch1["amps"]))
        )
        self._ensure("NONE", "A3 leave SERIES")
        self._ensure("PARALLEL", "A3 enter PARALLEL")
        ch1 = self._channel("CH1")
        self._try("parallel CURRENT 2.5", "CH1", _set(c, "source.current", 2.5))
        self._try("parallel VOLTAGE 31", "CH1", _set(c, "source.voltage", 31.0))
        self._try(
            "parallel CURRENT back",
            "CH1",
            _set(c, "source.current", float(ch1["amps"])),
        )
        self._try(
            "parallel VOLTAGE back",
            "CH1",
            _set(c, "source.voltage", float(ch1["volts"])),
        )
        self._ensure("NONE", "A3 leave PARALLEL")

    def _live(self) -> None:
        """A4: SERIES at 2 V, 0.1 A; CH3 disabled; CH1's timer 10 s; OUTPUT ON only
        after the person types yes, and only if everything still reads as set just
        before it."""
        c = self.catalog
        record: dict[str, Any] = {"readings": [], "outcome": None}
        self.result["live"] = record
        if dropped := self._a1_dropped():
            return self._not_started(
                f"in A1, {', '.join(dropped)} didn't keep SERIES for the whole poll"
            )
        # CH2's setpoints are bounded first, while it can be selected: if SERIES
        # dropped while live, CH2 would come on with them.
        self._ensure("NONE", "A4 bound CH2 first")
        bound = [
            (ch, _set(c, entry, value))
            for ch in ("CH1", "CH2")
            for entry, value in (
                ("source.voltage", LIVE_VOLTS),
                ("source.current", LIVE_AMPS),
            )
        ]
        prep = [
            ("CH3", _set(c, "output.enable", 0)),
            ("CH1", _set(c, "source.voltage", LIVE_VOLTS)),
            ("CH1", _set(c, "source.current", LIVE_AMPS)),
            ("CH1", _set(c, "output.timer.delay", LIVE_TIMER_S)),
            ("CH1", _set(c, "output.timer", True)),
            ("CH1", _set(c, "output.enable", 1)),
        ]
        try:
            self._prepare(bound)
            self._ensure("SERIES", "A4 enter SERIES")
            self._prepare(prep)
            record["before"] = before = self._state("A4 before OUTPUT ON")
            self._select("CH1")
        except probe._Skip as skip:
            return self._not_started(str(skip))
        except _NotStarted as why:
            return self._not_started(str(why))
        ch1, ch3 = before["channels"]["CH1"], before["channels"]["CH3"]
        if before["mode"] != "Series" or not (
            self._as_set(ch1) and _reads(ch3.get("enable"), 0)
        ):
            return self._not_started(
                f"the settings didn't read back as set: CH1 {ch1}, CH3 {ch3}"
            )
        # The 2230 has dropped SERIES about 6 s after a write (bench, 2026-12-17).
        record["settle"] = settle = self._poll_mode(POLL_S)
        if any(reply != "Series" for _, reply in settle):
            return self._not_started("SERIES didn't hold after the last write")
        prompt = (
            f"A4: the 2230 is in SERIES with CH1 at {LIVE_VOLTS:g} V and {LIVE_AMPS:g} A,"
            f" CH3 disabled, and CH1's timer at {LIVE_TIMER_S:g} s. Typing yes turns the"
            f" output on into the load; at about {LIVE_CHANGE_AT_S:g} s CH1 goes to"
            f" {LIVE_CHANGE_VOLTS:g} V; the script turns it off itself at"
            f" {LIVE_GIVE_UP_S:g} s if the timer hasn't. Watch the load's voltmeter."
            f" {STOP_ACTION}"
        )
        if not self.confirm(prompt):
            return self._not_started("the person at the bench didn't type yes")
        # Read again with nothing written since: the master and every channel off,
        # still SERIES, and CH1 (still selected) as set.
        assert self.selected == "CH1"
        self._confirm_off("A4 just before OUTPUT ON")
        record["just_before"] = now = {
            "mode": self._mode(),
            **{k: self._ask_line(self.q[k]) for k in LIVE_SETTINGS},
        }
        if now["mode"] != "Series" or not self._as_set(now):
            return self._not_started(f"just before OUTPUT ON it read {now}")
        self.go_given = True
        self.known_off = False
        start = self.clock()
        changed = False
        try:
            self._write("OUTPUT ON")
            while True:
                t = round(self.clock() - start, 2)
                reading = {
                    "t": t,
                    "master": self._ask_line(probe.OUTPUT_Q),
                    "channel_output": self._ask_line(self.q["channel_output"]),
                    "mode": self._mode(),
                    "volts": self._ask_line(probe.MEASURE_ALL, probe.MEASURE_LINE),
                }
                record["readings"].append(reading)
                self._emit("live", **reading)
                self.say(
                    f"A4 at {t:.1f} s: master {reading['master']},"
                    f" volts {reading['volts']}, mode {reading['mode']}"
                )
                volts = probe._volts(reading["volts"], LAYOUT_2230)
                if volts is None or any(abs(v) > LIVE_CEILING_V for v in volts):
                    record["outcome"] = (
                        f"turned off by the script: volts read {reading['volts']!r}"
                    )
                    break
                if reading["master"] == "0" and not probe._live(volts, CHANNELS):
                    record["outcome"] = f"off by itself at about {t:g} s"
                    break
                if reading["mode"] != "Series":
                    record["outcome"] = (
                        f"turned off by the script: the mode read {reading['mode']!r}"
                    )
                    break
                if t >= LIVE_GIVE_UP_S:
                    record["outcome"] = f"still on at {t:g} s: turned off by the script"
                    break
                if not changed and t >= LIVE_CHANGE_AT_S:
                    changed = True
                    record["change"] = {
                        "t": t,
                        "wire": _set(c, "source.voltage", LIVE_CHANGE_VOLTS),
                    }
                    record["change"]["errors"] = self._write(record["change"]["wire"])
                self.sleep(0.2)
        except (probe._Inconclusive, probe._BadReply) as error:
            record["outcome"] = f"a reply failed while live ({error}): turned off"
            self._off_now(str(error))
            raise probe._Stop(f"A4: {record['outcome']}") from None
        finally:
            self.go_given = False
        # The stop action returns the panel to local, where settings are ignored.
        self._send(probe.REMOTE)
        self._send(probe.OUTPUT_OFF)
        self.sleep(1.0)  # let the load drain the output before the off check
        record["after"] = self._state("A4 after")
        self.say(f"A4: {record['outcome']}. Note what the load read, for the report.")
        self._step("A4", outcome=record["outcome"])
        return None

    def _a1_dropped(self) -> list[str]:
        """The commands A4 sends that A1 didn't show keeping SERIES."""
        kept = {
            step["step"].removeprefix("A1 "): step.get("kept_series")
            for step in self.result["steps"]
        }
        return [name for name in A4_SENDS if kept.get(name) is not True]

    def _prepare(self, writes: list[tuple[str, str]]) -> None:
        """Writes with the outputs read off just before each; _NotStarted if one
        queues an error."""
        for channel, wire in writes:
            self._confirm_off(f"before {wire}")
            self._select(channel)
            if errors := self._write(wire):
                raise _NotStarted(f"{wire} queued {errors}")

    def _as_set(self, settings: dict[str, str]) -> bool:
        return all(_reads(settings.get(k), v) for k, v in LIVE_SETTINGS.items())

    def _not_started(self, why: str) -> None:
        """A4 ends without going live; A5 still puts everything back."""
        self.result["live"]["outcome"] = outcome = f"not started: {why}"
        self._step("A4", outcome=outcome)

    def _off_now(self, why: str) -> None:
        """Turn the outputs off after a failed reply while live: clear the link first
        (it doesn't energize), then remote and OUTPUT OFF."""
        try:
            self._clear_for_off()
            self._send(probe.REMOTE)
            self._send(probe.OUTPUT_OFF)
            self.result["live"]["off_after_fault"] = self._ask_line(probe.OUTPUT_Q)
        except Exception as error:  # noqa: BLE001 - recorded; the person is told
            self.result["live"]["off_failed"] = f"{why}; then {error!r}"
            self.say(f"A4: the script couldn't confirm the outputs off. {STOP_ACTION}")

    def _clear_for_off(self) -> None:
        """Clear before an OUTPUT OFF that may follow an unanswered query: a 2230
        ignores everything until then. A Ctrl-C during a reply leaves it so without
        poisoning the transport, so this doesn't wait for that."""
        self.t.clear(self.clock() + probe.CLEAR_DEADLINE_S)
        self.selected = None

    def _put_back(self, start: dict[str, Any]) -> None:
        """A5: independent mode, then each channel's start settings, caps last,
        enables after the master read off; then SERIES if asked."""
        c = self.catalog
        self._send(probe.REMOTE)  # in case the panel was returned to local
        self._ensure("NONE", "A5 leave the mode")
        skipped = {}
        for channel in CHANNELS:
            was = start["channels"][channel]
            if "skipped" in was:
                continue
            writes = [
                _set(c, "voltage.limit.state", False),
                _set(c, "source.voltage", float(was["volts"])),
                _set(c, "source.current", float(was["amps"])),
                _set(c, "voltage.limit", float(was["cap"])),
                _set(c, "voltage.limit.state", was["cap_on"] == "1"),
                _set(c, "output.timer.delay", float(was["delay"])),
                _set(c, "output.timer", was["timer"] == "1"),
                _set(c, "output.enable", int(was["enable"])),
            ]
            try:
                for wire in writes:
                    self._confirm_off(f"before {wire}")
                    self._select(channel)
                    self._write(wire)
            except probe._Skip as skip:
                skipped[channel] = str(skip)
        if self.end_mode == "SERIES":
            self._ensure("SERIES", "A5 end in SERIES")
        end = self.result["end"] = self._state("end")
        moved = {
            ch: {
                k: (start["channels"][ch].get(k), v)
                for k, v in values.items()
                if start["channels"][ch].get(k) != v
            }
            for ch, values in end["channels"].items()
            if "skipped" not in values
        }
        self._step(
            "A5",
            differs_from_start={ch: d for ch, d in moved.items() if d},
            not_put_back=skipped,
        )

    # Ending

    def run(self) -> dict:
        try:
            try:
                self._preconditions()
                self._errors_before()
                self._enter_remote()
                self._steps()
                self._finish()
                self.result["complete"] = True
            except probe._Stop as stop:
                self._salvage()
                self._stopped(str(stop))
            except probe._Inconclusive as error:
                # No reply outside A4, so the master has stayed off: clear and stop.
                try:
                    self._recover("a step", str(error))
                    self._salvage()
                    self._stopped(f"no reply ({error}); cleared with the outputs off")
                except probe._Stop as stop:
                    self._stopped(str(stop))
            except Exception as error:  # noqa: BLE001 - recorded and returned
                self.result["traceback"] = traceback.format_exc()
                self._salvage()
                self._stopped(f"fault: {error!r}")
        except BaseException as error:
            earlier = self.result["stopped"]
            self.result["stopped"] = f"interrupted: {error!r}" + (
                f"; it had stopped: {earlier}" if earlier else ""
            )
            self._hand_back()
            raise
        self._emit("finished", complete=self.result["complete"])
        return self.result

    def _salvage(self) -> None:
        """After a stop with the outputs read off and the link usable, put the start
        settings back, best effort, so the panel's Output key doesn't apply what a
        step left (A3's 40 V, say). Each write still follows an off read."""
        start = self.result.get("start")
        if (
            start is None
            or not self.result["steps"]  # nothing written yet: leave the panel be
            or self.result.get("end") is not None
            or not self.known_off
            or not self.identity_accepted
            or self.gone
            or self.t.poisoned
        ):
            return
        try:
            self._put_back(start)
            self.result["put_back_after_stop"] = True
        except Exception as error:  # noqa: BLE001 - recorded; the stop is reported
            self.result["put_back_after_stop"] = f"failed: {error!r}"

    def _hand_back(self) -> None:
        """Turn the outputs off first if they might be on, then local."""
        if not self.known_off and self.gone:
            self.say(f"The supply disconnected; the outputs may be on. {STOP_ACTION}")
        if not self.known_off and self.identity_accepted and not self.gone:
            try:
                self._clear_for_off()
                self._send(probe.REMOTE)
                self._send(probe.OUTPUT_OFF)
                self.in_remote = True
                self.result["off_at_stop"] = self._ask_line(probe.OUTPUT_Q)
            except Exception as error:  # noqa: BLE001 - recorded; the person is told
                self.result["off_at_stop_failed"] = repr(error)
                self.say(f"The outputs may still be on. {STOP_ACTION}")
        super()._hand_back()


def run_combine_probe(
    transport: Transport,
    caps: dict,
    report: Callable[[dict], None],
    *,
    identity: probe.Identity,
    confirm: Callable[[str], bool],
    say: Callable[[str], None] = lambda text: None,
    live: bool = True,
    end_mode: str = "NONE",
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    catalog: Catalog | None = None,
    result: dict | None = None,
    redact: probe._SerialRedactor | None = None,
) -> dict:
    """Run session A on an open transport (opened with ``StbMode.NONE``)."""
    catalog = catalog or load_catalog(probe.CATALOG_PATH)
    redactor = redact or probe._SerialRedactor(
        identity.serial, identity.usb_serial, keep_serials=False
    )
    run = _CombineRun(
        transport,
        caps,
        lambda record: report(redactor.value(record)),
        clock,
        sleep,
        catalog,
        identity,
        result,
        redact=redactor,
        confirm=confirm,
        say=say,
        live=live,
        end_mode=end_mode,
    )
    try:
        return run.run()
    finally:
        run.result.update(redactor.value(run.result))


DRY_RUN = """\
Session A on a three-channel 2230 (Plan 1.2), in order:
  start  read everything; the master must read 0, every channel off, mode NONE
  A2     INSTRUMENT:COMBINE:SERIES, :OFF, :PARALLEL, :OFF; the state after each
  A1     in SERIES, each alone, then {poll:g} s of INSTRUMENT:COMBINE? polls:
         OUTPUT OFF; CH3 CHANNEL:OUTPUT OFF; CH3 OUTPUT:ENABLE 0;
         CH1 CHANNEL:OUTPUT OFF; CH1 OUTPUT:ENABLE 0; INSTRUMENT:SELECT CH1;
         CH1 OUTPUT:ENABLE 1 (master off); CH1 timer delay and state, setpoints
         (each written as just read); SERIES re-entered wherever it dropped
  A3     SERIES: CH1 VOLTAGE 40, CURRENT 1.6, cap 45 on, VOLTAGE 50, cap off,
         setpoints back; PARALLEL: CURRENT 2.5, VOLTAGE 31, setpoints back
  A4     only if A1 showed every command A4 sends keeping SERIES: CH1 and CH2 at
         {v:g} V, {a:g} A while independent; SERIES; CH3 disabled; CH1 timer
         {timer:g} s; {poll:g} s of mode polls; after you type yes, everything read
         again, then OUTPUT ON, readings, VOLTAGE {change:g} at {at:g} s, off by the
         timer or by the script at {give_up:g} s or if the mode changes
  A5     independent; each channel's start setpoints, caps, timers, enables;
         the selection; local
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="combine_probe_2230",
        description="Plan 1.2's session A: series and parallel on a Keithley 2230,"
        " run by a person at the bench with the Beamfind service stopped.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the steps; open nothing"
    )
    parser.add_argument("--config", type=Path, metavar="PATH", help="the bench file")
    parser.add_argument("--unit", metavar="NAME", help="the bench file's 2230 unit")
    parser.add_argument(
        "--skip-live", action="store_true", help="leave out A4, the live check"
    )
    parser.add_argument(
        "--end-series", action="store_true", help="leave the 2230 in SERIES at the end"
    )
    parser.add_argument(
        "--keep-serials", action="store_true", help="keep serial numbers in the report"
    )
    parser.add_argument(
        "--report", type=Path, metavar="PATH", help="where to write the JSON report"
    )
    args = parser.parse_args(argv)
    if args.dry_run:
        print(
            DRY_RUN.format(
                poll=POLL_S,
                v=LIVE_VOLTS,
                a=LIVE_AMPS,
                timer=LIVE_TIMER_S,
                change=LIVE_CHANGE_VOLTS,
                at=LIVE_CHANGE_AT_S,
                give_up=LIVE_GIVE_UP_S,
            ),
            end="",
        )
        return 0
    redact = probe._SerialRedactor(keep_serials=args.keep_serials)
    config_path = (args.config or probe.DEFAULT_CONFIG).expanduser()
    try:
        unit = probe.choose_unit(load_bench(config_path), args.unit)
    except ConfigError as error:
        print(f"combine probe: {config_path}: {error}", file=sys.stderr)
        return 1
    redact.add(unit.usb_serial)
    redact.add(unit.instrument_serial)
    if layout_for(unit.limits) is not LAYOUT_2230:
        print("combine probe: the unit must be a three-channel 2230", file=sys.stderr)
        return 1
    identity = probe.Identity(unit.usb_serial, unit.instrument_serial, LAYOUT_2230)
    started = datetime.now(UTC)
    path = args.report or Path(f"combine-probe-2230-{started:%Y%m%dT%H%M%SZ}.json")
    try:
        node = find_usbtmc(probe.VID, probe.PIDS, unit.usb_serial)
        if node is None:
            print(
                f"combine probe: unit {unit.name}'s supply was not found",
                file=sys.stderr,
            )
            return 1
        caps = interface_caps(node)
        transport = open_usbtmc(probe.VID, probe.PIDS, unit.usb_serial, StbMode.NONE)
        transport.open()
    except (DiscoveryError, TransportError, OSError) as error:
        print(f"combine probe: {redact.text(str(error))}", file=sys.stderr)
        return 1

    def progress(record: dict) -> None:
        print(json.dumps(record, default=str), file=sys.stderr, flush=True)

    def say(text: str) -> None:
        try:
            print(f"\n>>> {text}", file=sys.stderr, flush=True)
        except OSError:  # the terminal went away; the turn-off mustn't wait on it
            pass

    def confirm(text: str) -> bool:
        """Only a yes typed after the prompt counts; Ctrl-C there is a no."""
        say(text)
        try:
            if sys.stdin.isatty():
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
            print(
                ">>> Type yes to turn the output on, anything else to skip: ",
                end="",
                file=sys.stderr,
                flush=True,
            )
            return sys.stdin.readline().strip() == "yes"
        except KeyboardInterrupt, OSError:
            return False

    report: dict[str, Any] = {
        "probe": "combine_probe_2230",
        "date": started.isoformat(timespec="seconds"),
    }

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt(signal.Signals(signum).name)

    # A dropped ssh link or a kill takes the Ctrl-C path, which turns the outputs off.
    previous = {
        signum: signal.signal(signum, interrupt)
        for signum in (signal.SIGHUP, signal.SIGTERM)
    }
    interrupted = False
    try:
        run_combine_probe(
            transport,
            caps,
            progress,
            identity=identity,
            confirm=confirm,
            say=say,
            live=not args.skip_live,
            end_mode="SERIES" if args.end_series else "NONE",
            result=report,
            redact=redact,
        )
    except KeyboardInterrupt:
        interrupted = True
    finally:
        transport.close()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    path.write_text(json.dumps(redact.value(report), indent=2, default=str) + "\n")
    print(f"report: {path}")
    print(f"complete: {report.get('complete')}; stopped: {report.get('stopped')}")
    if interrupted:
        return 130
    return 0 if report.get("complete") else 1


if __name__ == "__main__":
    sys.exit(main())
