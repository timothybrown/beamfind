"""The words on the page. Python decides them, and the page only paints what it gets here.

``rows`` makes everything that's shown from a view of Beamfind's door: the bar at the top, a
tile for each instrument, and the big view for across the room. It runs again each second, so
ages and countdowns are words too.

**Unknown is never worded as off,** and ``last_read_off`` never as plain "off".
"""

import math
import time
from typing import Any
from urllib.parse import quote

WAS_S = 60.0  # older than this, it "was" on
FADES_S = (10.0, 300.0)  # a value fades from the first age on, over the second
REPORT_S = 600.0  # how long the bar tells of the last stop
LIGHTS = {"led": "red", "vfd": "green", "lcd": "blue", "crt": "white"}  # and its color
DRAWS = ("numeric", "alpha", "matrix", "screen")
COLORS = ("red", "green", "amber", "blue", "white", "grey")
PREFIXES = {-9: "n", -6: "µ", -3: "m", 0: "", 3: "k", 6: "M", 9: "G"}
KINDS = {"ac_dc": "AC+DC", "ac": "AC", "dc": "DC"}  # the first that fits
STOPPED = "Claude can still ask to turn things on."
NOT_READING = "Beamfind didn't start reading. Try again."
CANNOT_READ = "This Beamfind can't read by itself yet. Update or restart it."
# Why the door didn't read one. Of one that's off the tile says so already.
NOT_READ = {
    "in_use": "Not read: Claude is using it.",
    "panel": "Not read: its panel is yours.",
    "fault": "Not read: it's set aside after a fault. Ask Claude about it.",
    "takes_panel": "Read once, since reading takes its panel for a moment.",
    "failed": "It didn't answer. To try it again, end the reading and press Read now.",
    "bus": "Not read: its GPIB bus is in use.",
    "shares_bus": "Read once, since others share its GPIB bus.",
    "no_reading": "No reading came. It may be off, in Hold or without a signal.",
    "never": "Only Claude reads this one.",
}
type Words = dict[str, Any]


def ago(seconds: float) -> str:
    if seconds < 1.5:
        return "just now"
    if seconds < 90:
        return f"{seconds:.0f} s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    return f"{seconds / 3600:.0f} h ago"


def countdown(seconds: float) -> str:
    whole = max(0, int(seconds))
    hours, minutes = whole // 3600, whole % 3600 // 60
    return (
        f"{hours}:{minutes:02}:{whole % 60:02}"
        if hours
        else f"{minutes}:{whole % 60:02}"
    )


def clock(epoch: float, *, seconds: bool = False) -> str:
    return time.strftime("%H:%M:%S" if seconds else "%H:%M", time.localtime(epoch))


def symbol(unit: str | None) -> str:
    return {"ohm": "Ω", "unknown": "", None: ""}.get(unit, unit or "")


def number(
    value: float, unit: str | None, step: float | None = None
) -> tuple[str, str]:
    """The digits and the unit: 9831.5 ohm is 9.8315 kΩ. ``step`` is that of the last digit,
    if it's known: then all of them show, as on the instrument."""
    sign = symbol(unit)
    power = 0
    if sign and value and not 0.1 <= abs(value) < 1000 and "pp" not in sign:
        power = max(-9, min(9, math.floor(math.log10(abs(value)) / 3) * 3))
    digits = f"{value / 10**power:.7g}"
    if step:
        places = max(0, math.ceil(power - math.log10(step) - 1e-9))
        digits = f"{value / 10**power:.{places}f}"
    return digits, PREFIXES[power] + sign


def state_word(state: str, age: float | None) -> str:
    """An output's state. Beamfind never says plain "off", since a key at the panel may have
    been pressed since. Anything that isn't known here is unknown."""
    if state == "last_read_off":
        return "was off"
    if state != "on":
        return "unknown"
    return "on" if age is not None and age <= WAS_S else "was on"


def look(display: str | None) -> Words:
    """How it lights, what it can draw and its color, as in ``vfd numeric green``."""
    lights, draws, color = [*(display or "").split(), "", "", ""][:3]
    if lights not in LIGHTS or draws not in DRAWS:
        lights, draws = "lcd", "screen"
    return {
        "lights": lights,
        "draws": draws,
        "color": color if color in COLORS else LIGHTS[lights],
    }


def who(label: str) -> str:
    """A session by its label. Claude Code's has only the one that its connection gives it."""
    return "Claude" if label == "bridge" else label


def _named(pairs: list) -> str:
    """Those with a name. TRIGGER_OUT, as the bench file has it, is Trigger Out."""
    return ", ".join(
        f"{pair[0]} {pair[1].replace('_', ' ').title() if '_' in pair[1] else pair[1]}"
        for pair in pairs
        if pair[1]
    )


def _lines(readings: list[Words], state: str) -> list[str]:
    """An output's numbers: what it gives while on, else what it's set to. So too while it's
    on and nothing was measured since a change."""
    by = {r["name"]: r for r in readings}
    measured, signal = ("volts", "amps", "watts"), ("shape", "frequency", "amplitude")
    if state != "on" or not by.keys() & {*measured}:
        measured = ("volts_set", "set")
    before = {"volts_set": "set ", "set": "set ", "offset": "offset "}
    if (by.get("shape") or {}).get("text") == "dc":
        signal, before["offset"] = ("offset", "shape"), "set "
    elif (by.get("offset") or {}).get("value"):
        signal += ("offset",)
    wanted = measured + signal
    lines = []
    for name in wanted:
        if (r := by.get(name)) is None:
            continue
        if r["value"] is None:
            lines.append(str(r["text"]))
            continue
        digits, unit = (
            (f"{r['value']:.3f}", r["unit"])
            if name in ("volts", "amps", "watts")
            else number(r["value"], r["unit"])
        )
        lines.append(f"{before.get(name, '')}{digits} {unit}")
    return lines


def _more(unit: Words, bench: Words) -> list[str]:
    """What a tile tells when it's opened."""
    said = []
    for o in unit["outputs"]:
        if o["wired_to"]:
            said.append(f"{o['name']} goes to: {o['wired_to']}.")
        if (yes := o["approved_by"]) and o["state"] == "on":
            how = {"prompt": "after your yes", "arming": "inside a grant"}
            said.append(
                f"{o['name']}: {who(yes['by'])} last turned it on or changed it at"
                f" {clock(yes['at'])}, {how.get(yes['route'], 'by ' + yes['route'])}."
            )
        if grants := o["may_turn_on"]:
            allowed = ", ".join(who(grant["by"]) for grant in grants)
            said.append(f"{allowed} may turn on {o['name']} without asking you.")
    for key in ("cannot_switch", "voltage_left"):
        said += [text for name, _, text in bench[key] if name == unit["name"]]
    if holder := unit["holder"]:
        said.append(f"{who(holder['by'])} is using it.")
    if unit["panel_stop"]:
        said.append(f"To stop it at its panel: {unit['panel_stop']}")
    return said or ["Nothing more is known of it."]


def _tile(
    unit: Words,
    view: Words,
    looks: dict[str, str],
    unsure: bool,
    lost: bool = False,
    why: str | None = None,
) -> Words:
    """``unsure``: no output's state counts. ``lost``: nothing does. ``why`` it wasn't read."""
    now, name = view["time"], unit["name"]
    readings = [] if lost else unit["readings"]
    times = [r["read_at"] for r in readings]
    if not times:
        times = [o["read_at"] for o in unit["outputs"] if o["read_at"] is not None]
    age = max(0.0, now - min(times)) if times else None
    older = " or longer" if any(r["may_be_older"] for r in readings) else ""
    cells = []
    for o in unit["outputs"]:
        since = None if o["read_at"] is None else now - o["read_at"]
        state = "unknown" if unsure else o["state"]
        word = state_word(state, since)
        mine = [r for r in readings if r["output"] == o["name"]]
        cells.append(
            {
                "label": f"{o['name']} {word}",
                "lamp": "unknown"
                if word == "unknown"
                else state.replace("last_read_", ""),
                "lines": _lines(mine, state) if word != "unknown" else [],
            }
        )
    values = []
    for r in readings:
        if r["output"] is None:
            digits, symbol = (
                number(r["value"], r["unit"], r.get("resolution"))
                if r["value"] is not None
                else (str(r["text"]), "")
            )
            fits = (
                what
                for how, what in KINDS.items()
                if f"{r['name']}_".startswith(f"{how}_")
            )
            what = next(fits, "")
            label = r["name"] if unit["kind"] in ("switch", "scope") else what
            values.append({"digits": digits, "unit": f"{symbol} {label}".strip()})
    away = name in view["bench"]["not_reached"]
    note = picture = ""
    if away:
        note = "Can't be reached. Mostly that means it's switched off."
        if unit.get("last_answered"):
            note += f" Last answered {day(unit['last_answered'])}."
        if unit.get("on_usb"):
            note = "It's on USB now, and nobody has asked it yet."
    elif unit["picture_at"]:
        picture = f"/picture/{quote(name)}?{unit['picture_at']}"
        note = f"Claude took a picture of its screen {ago(now - unit['picture_at'])}."
    elif not cells and not values and not lost and why not in NOT_READ:
        note = "No reading yet"
    if not lost and why in NOT_READ:
        note = f"{note} {NOT_READ[why]}".strip()
    first, over = FADES_S
    return {
        "name": name,
        "model": unit["model"] or "",
        "look": look(looks.get(name) or unit["display"]),
        "away": away,
        "age": "" if age is None or away or lost else f"{ago(age)}{older}",
        "fade": 0.0
        if age is None
        else round(max(0.0, 1 - max(0.0, age - first) / over), 2),
        "cells": cells,
        "values": values,
        "note": note,
        "picture": picture,
        "more": _more(unit, view["bench"]),
    }


def _outputs(view: Words, state: str) -> list[tuple[Words, Words]]:
    return [
        (u, o) for u in view["instruments"] for o in u["outputs"] if o["state"] == state
    ]


def _timers(on: list[tuple[Words, Words]], now: float) -> tuple[str, str]:
    """When they go off, as a sentence and as a countdown."""
    bare, late, vague, due = [], [], [], []
    for unit, output in on:
        name, timer = f"{unit['name']} {output['name']}", output["timer"]
        if timer is None:
            bare.append(name)
        elif timer["overdue"]:
            late.append(name)
        elif timer["off_at"] is None:
            vague.append(name)
        else:
            due.append(timer["off_at"])
    if late:
        return f"The timer of {', '.join(late)} is overdue. Stop it yourself.", ""
    if bare:
        return f"No timer known: {', '.join(bare)}.", ""
    if vague:
        return f"Goes off by itself, no time known: {', '.join(vague)}.", ""
    left = countdown(max(due) - now)
    one = "It goes off" if len(on) == 1 else "They go off"
    last = len({round(off_at) for off_at in due}) > 1
    return f"{'The last goes off' if last else one} in {left}.", left


def _last_read(view: Words) -> str:
    times = [
        o["read_at"] for u in view["instruments"] for o in u["outputs"] if o["read_at"]
    ]
    return f", as last read {ago(view['time'] - min(times))}" if times else ""


def _beside(bench: Words) -> list[str]:
    said = []
    if live := _named(bench["cannot_switch"]):
        said.append(f"Not counted, may be live: {live}.")
    if bench["voltage_left"]:
        said.append(
            f"Off, but may still have voltage: {_named(bench['voltage_left'])}."
        )
    if bench["not_reached"]:
        said.append(f"Can't be reached: {', '.join(bench['not_reached'])}.")
    return said


def stop_words(
    stop: Words | None, view: Words | None, now: float
) -> tuple[str, list[str]]:
    """What the bar says of a stop: its first sentence and the rest, or nothing."""
    if stop is None:
        return "", []
    at = clock(stop["sent_at"], seconds=True)
    if stop["state"] == "waiting":
        panels = [
            f"{u['name']}: {u['panel_stop'] or 'stop it at its panel.'}"
            for u in (view or {}).get("instruments", ())
            if u["outputs"]
        ]
        return f"Stop sent {at}. Waiting for Beamfind.", panels
    if now - stop["sent_at"] > REPORT_S:
        return "", []
    if stop["state"] == "failed":
        return f"The stop sent at {at} got no whole answer. Stop at the panels.", []
    each = [(n, i) for n, i in stop["report"]["instruments"].items()]
    off = sum(s == "off" for _, i in each for s in i["outputs"].values())
    left = [f"{n} {o}" for n, i in each for o, s in i["outputs"].items() if s != "off"]
    said = [f"Read off: {off}."]
    if left:
        said = [f"Not read off: {', '.join(left)}.", *said]
        said += [
            f"{n}: {i['panel_stop']}"
            for n, i in each
            if i["panel_stop"] and set(i["outputs"].values()) - {"off"}
        ]
    if view is None and (live := _named(stop["report"].get("cannot_switch", []))):
        said.append(f"Stop doesn't reach: {live}.")
    return f"A stop was sent at {at}.", [*said, STOPPED]


def day(epoch: float) -> str:
    """1 Jan 14:02."""
    when = time.localtime(epoch)
    return f"{when.tm_mday} {time.strftime('%b %H:%M', when)}"


def listed(names: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def source(of: Words, put_up: float) -> str:
    """Where a sheet is from, and when. A recording is "saved", since its trigger can have
    come long before."""
    if of["kind"] == "upload":
        return f"Made by Claude, put up {day(put_up)}. Beamfind didn't check it."
    if of["kind"] == "screen":
        return f"{of['instrument']}'s screen, taken {day(of['taken_at'])}."
    said = f"{of['instrument']} {listed(of['channels'])}"
    if of["triggered_between"]:
        first, last = of["triggered_between"]
        when = (
            day(last) if last - first < 60 else f"between {day(first)} and {day(last)}"
        )
        said += f", triggered {when}"
    said += f", saved {day(of['taken_at'])}."
    return said + (" Nobody knows how much older it is." if of["may_be_older"] else "")


def put_up(title: str, watching: int, address: str) -> str:
    """What Claude hears of a sheet that's up."""
    if not watching:
        open_by = f"Nobody has the page open. It's at {address}/#board."
    else:
        open_by = f"{watching} {'has' if watching == 1 else 'have'} the page open."
    return f'On the whiteboard: "{title}". {open_by}'


def rows(
    view: Words | None,
    problem: str,
    stop: Words | None,
    looks: dict[str, str],
    now: float,
    why: dict[str, str | None] | None = None,
) -> Words:
    """All that the page shows. ``view`` is the last one, and ``problem`` says why there's no
    newer one. Then nothing in it counts as known. ``why`` has what the door said of each
    instrument that it didn't read."""
    waiting = stop is not None and stop["state"] == "waiting"
    headline, said = stop_words(stop, view, now)
    unsure = bool(problem) or waiting
    if view is None or problem:
        problem = problem or "Beamfind isn't running. Nothing here is known."
        shown = [] if view is None else view["instruments"]
        tiles = [_tile(u, view, looks, True, lost=True) for u in shown]
        bar = {"mood": "lost", "headline": headline or problem, "said": said}
        if headline:
            bar["said"] = [problem, *said]
        room = {"headline": "Unknown", "numbers": [], "rest": problem}
        return {"bar": bar, "tiles": tiles, "room": room}
    bench, word = view["bench"], "unknown" if waiting else view["bench"]["word"]
    why = why or {}
    tiles = [
        _tile(u, view, looks, unsure, why=why.get(u["name"]))
        for u in view["instruments"]
    ]
    on, numbers, rest = _outputs(view, "on"), [], ""
    beside = _beside(bench)
    if word == "on":
        mood, big = "on", f"{len(on)} on"
        when, left = _timers(on, view["time"])
        said_first = [f"{len(on)} on.", when]
        for u, o in on[:4]:
            read = ago(view["time"] - o["read_at"]) if o["read_at"] else "age unknown"
            name = f"{u['name']} {o['name']}, {read}"
            mine = [r for r in u["readings"] if r["output"] == o["name"]]
            lines = []
            for line in _lines(mine, "on"):  # the digits' font can't spell a word
                ending = " set" if line.startswith("set ") else ""
                lines.append(line.removeprefix("set ") + ending)
            line = next((one for one in lines if one[0] in "-0123456789"), "")
            digits, _, symbol = line.partition(" ")
            numbers.append({"label": name, "digits": digits, "unit": symbol})
        if left:
            numbers.append({"label": "Off in", "digits": left, "unit": ""})
        if bench["unknown"]:
            beside.insert(0, f"Unknown: {_named(bench['unknown'])}.")
    elif word in ("last_read_off", "answering_off"):
        mood, big = "calm", "Nothing on"
        if word == "answering_off":
            big = "Nothing seen on"
        said_first = [f"Nothing reads on{_last_read(view)}."]
        rest = said_first[0]
    else:
        mood, big = "unknown", "Unknown"
        said_first = [f"Unknown: {_named(bench['unknown']) or 'every output'}."]
    if headline:
        now_first = word == "on" or (word == "unknown" and not waiting)
        told = [headline, *said]
        said_first = [*said_first, *told] if now_first else [*told, *said_first]
    bar = {"mood": "waiting" if waiting else mood, "headline": said_first[0]}
    bar["said"] = [*said_first[1:], *beside]
    rest = " ".join(filter(None, [rest, *([headline] if headline else []), *beside]))
    return {
        "bar": bar,
        "tiles": tiles,
        "room": {"headline": big, "numbers": numbers, "rest": rest},
    }
