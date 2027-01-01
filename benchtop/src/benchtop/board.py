"""The whiteboard: the sheets that Claude puts up for the user, and where they're kept.

**A sheet keeps its own copy** of what it shows. Beamfind deletes recordings, and the last
picture of a scope's screen changes. So Beamfind is asked once, as the sheet goes up.

A plot or a picture that Claude made comes with a PUT to an address that works once. Nobody
has checked those, and the page says so. Nothing on the board goes back to Claude.
"""

import asyncio
import base64
import json
import logging
import math
import re
import secrets
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from benchtop import door, plot

log = logging.getLogger("benchtop")
KEEP = 50
OFFER_S = 120.0
UPLOAD_MAX = 2_000_000
ASK_S = 30.0
SERIES_MAX = 8
ID = re.compile(r"[0-9]{13,20}")
STARTS = {"png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff"}
GONE = (
    "This address isn't good any more. Each works once, for two minutes. Call board_show"
    " again."
)
TOO_BIG = "That's more than 2 MB. Nothing was put up."
NOT_SAVED = "Nothing was put up: benchtop couldn't save the sheet."


class NotUp(Exception):
    """Why no sheet went up, in words for Claude, and the HTTP status for an upload."""

    def __init__(self, said: str, status: int = 400) -> None:
        super().__init__(said)
        self.status = status


def lines(body: bytes) -> dict[str, Any]:
    """The plots of an uploaded file of lines. A ValueError says what's wrong with it."""

    def no_number(text: str) -> None:
        raise ValueError(f"{text} isn't a number. Use null for a gap")

    try:
        given = json.loads(body, parse_constant=no_number)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as e:
        raise ValueError("it isn't JSON") from e
    units = [
        given.get(k) if isinstance(given, dict) else None for k in ("x_unit", "y_unit")
    ]
    for name, unit in zip(("x_unit", "y_unit"), units, strict=True):
        if not isinstance(unit, str) or len(unit) > 20:
            raise ValueError(f"it has no `{name}`")
    series = given.get("series")
    if not isinstance(series, list) or not 1 <= len(series) <= SERIES_MAX:
        raise ValueError(f"`series` needs 1 to {SERIES_MAX} entries")

    def number(value: Any) -> bool:
        good = isinstance(value, int | float) and not isinstance(value, bool)
        return good and abs(value) <= 1e30

    drawn, covers = [], []
    for n, one in enumerate(series, 1):
        for key in ("x0", "dx"):
            if not isinstance(one, dict) or not number(one.get(key)):
                raise ValueError(f"series {n} has no `{key}`")
        if units[0] == "s" and one["x0"] > 1e8:
            raise ValueError(
                f"series {n} starts at a clock time. In seconds, count `x0` from the start"
                " of the log"
            )
        if one["dx"] <= 0:
            raise ValueError(f"series {n} has a `dx` that isn't above 0")
        y = one.get("y")
        if not isinstance(y, list) or not all(v is None or number(v) for v in y):
            raise ValueError(f"series {n} has no `y` of numbers and nulls")
        if all(v is None for v in y):
            raise ValueError(f"series {n} has no values")
        covers += [one["x0"], one["x0"] + (len(y) - 1) * one["dx"]]
        name = str(one.get("name") or f"Series {n}")[:40]
        drawn.append((name, [*plot.columns(y, one["x0"], one["dx"])]))
    return {"plots": plot.plots({units[1]: drawn}, [], units[0], covers), "notes": []}


def recording(asked: dict[str, Any], answers: list[dict[str, Any]]) -> dict[str, Any]:
    """A sheet's part from the door's answers, one for each channel."""
    groups: dict[str, list] = {}
    digital, notes = [], []
    for answer in answers:
        name = f"{answer['channel']}: " if len(answers) > 1 else ""
        if "words" in answer:
            digital = [(one, plot.levels(answer, one)) for one in answer["lines"]]
            if answer["cut"]:
                notes.append(
                    f"The lines are drawn as far as {plot.amount(answer['shown_to_s'], 's')}."
                    " After that there are more changes than fit."
                )
        else:
            line = (answer["channel"], plot.recorded(answer))
            groups.setdefault(answer["unit"], []).append(line)
            if answer["unit"] == "unknown":
                notes.append(f"{name}The unit isn't known.")
        notes += [name + note for note in answer["notes"]]
    notes += answers[0]["recording_notes"]
    kept = ("instrument", "taken_at", "may_be_older", "triggered_between")
    of = {"kind": "capture", "channels": asked["channels"]}
    of |= {key: answers[0][key] for key in kept}
    covers = [answer[end] for answer in answers for end in ("from_s", "to_s")]
    made = plot.plots(groups, digital, "s", covers)
    return {"from": of, "plots": made, "notes": [*dict.fromkeys(notes)]}


class Board:
    def __init__(self, folder: Path, its_door: Path) -> None:
        self.folder, self._door = folder, its_door
        self._offers: dict[str, tuple[dict[str, Any], float]] = {}
        self._lock = asyncio.Lock()
        self.sheets: list[dict[str, Any]] = []  # the newest first
        names = [p.stem for p in folder.glob("*.json") if ID.fullmatch(p.stem)]
        for name in sorted(names, key=int, reverse=True):
            try:
                self.sheets.append(self._entry(self.read(name)))
            except OSError, ValueError, KeyError, TypeError:
                log.warning("couldn't read the sheet %s", name)

    @staticmethod
    def _entry(sheet: dict[str, Any]) -> dict[str, Any]:
        return {"id": sheet["id"], "title": sheet["title"], "picture": "image" in sheet}

    def read(self, sheet_id: str) -> dict[str, Any]:
        return json.loads((self.folder / f"{sheet_id}.json").read_bytes())

    async def show(self, asked: dict[str, Any]) -> str | None:
        """Put a sheet up, or give the token that an upload can come with."""
        sheet = {"title": asked["title"], "text": asked["text"]}
        try:
            if capture := asked.get("capture"):
                given = {k: capture[k] for k in ("start_s", "stop_s") if k in capture}
                given["id"] = capture["id"]
                answers = [
                    await door.ask(
                        self._door, "capture", ASK_S, channel=channel, **given
                    )
                    for channel in capture["channels"]
                ]
                sheet |= await asyncio.to_thread(recording, capture, answers)
                await self._put(sheet)
            elif scope := asked.get("screen"):
                shot = await door.ask(self._door, "picture", ASK_S, instrument=scope)
                of = {
                    "kind": "screen",
                    "instrument": scope,
                    "taken_at": shot["taken_at"],
                }
                sheet |= {"from": of, "image": "png"}
                await self._put(sheet, base64.b64decode(shot["png"]))
            else:
                return self._offer(sheet | {"upload": asked["upload"]})
        except door.NoDoor as e:
            raise NotUp(
                "Beamfind isn't running, so there's no recording or picture to show."
                " Nothing was put up."
            ) from e
        except door.Refused as e:
            raise NotUp(f"Nothing was put up: {e}") from e
        except (door.NoAnswer, door.OtherVersion) as e:
            raise NotUp("Nothing was put up: Beamfind's answer can't be read.") from e
        return None

    def _offer(self, sheet: dict[str, Any]) -> str:
        now = time.monotonic()
        self._offers = {t: o for t, o in self._offers.items() if o[1] > now}
        token = secrets.token_urlsafe(18)
        self._offers[token] = sheet, now + OFFER_S
        return token

    def offered(self, token: str) -> dict[str, Any]:
        sheet, until = self._offers.get(token, ({}, -math.inf))
        if time.monotonic() > until:
            raise NotUp(GONE, 404)
        return sheet

    async def take(self, token: str, body: bytes) -> None:
        """An upload. One that's refused leaves the address good for a second try."""
        sheet = dict(self.offered(token))
        kind = sheet.pop("upload")
        sheet["from"] = {"kind": "upload"}
        if kind == "lines":
            try:
                sheet |= await asyncio.to_thread(lines, body)
            except ValueError as e:
                raise NotUp(
                    f"Those lines can't be drawn: {e}. Nothing was put up."
                ) from e
        elif body.startswith(STARTS[kind]):
            sheet["image"] = kind
        else:
            raise NotUp(f"That isn't a {kind.upper()}. Nothing was put up.")
        if self._offers.pop(token, None) is None:  # another came first
            raise NotUp(GONE, 404)
        await self._put(sheet, body if "image" in sheet else None)

    async def _put(self, sheet: dict[str, Any], image: bytes | None = None) -> None:
        async with self._lock:
            newest = int(self.sheets[0]["id"]) if self.sheets else 0
            sheet["put_up"] = time.time()
            sheet["id"] = str(max(newest + 1, int(sheet["put_up"] * 1000)))
            try:
                await asyncio.to_thread(self._write, sheet, image)
            except OSError as e:
                log.exception("couldn't save a sheet")
                raise NotUp(NOT_SAVED, 500) from e
            self.sheets.insert(0, self._entry(sheet))
            old, self.sheets = self.sheets[KEEP:], self.sheets[:KEEP]
            await asyncio.to_thread(self._clear, old)

    def _clear(self, old: list[dict[str, Any]]) -> None:
        for entry in old:
            for path in self.folder.glob(f"{entry['id']}.*"):
                with suppress(OSError):
                    path.unlink()

    def _write(self, sheet: dict[str, Any], image: bytes | None) -> None:
        """Its JSON last and in one step, so a sheet is there whole or not at all."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if image is not None:
            (self.folder / f"{sheet['id']}.{sheet['image']}").write_bytes(image)
        new = self.folder / f"{sheet['id']}.new"
        new.write_text(json.dumps(sheet))
        new.replace(self.folder / f"{sheet['id']}.json")
