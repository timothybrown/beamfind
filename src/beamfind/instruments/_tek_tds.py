"""What Tektronix's TDS scopes have in common, those from the 1990s and the small ones after
2002: they say with each record what it is, they have no PNG, and a setup of theirs goes
back setting by setting.

``TekTDSScope`` is a ``TekScope``. Each family has its catalog, its record's form and its
limits. "TDS PM" is the TDS Family Oscilloscopes Programmer Manual, 070-9876-00."""

import re
import struct
import zlib
from abc import abstractmethod
from collections.abc import Mapping, Sequence
from typing import ClassVar

import numpy as np

from beamfind.catalog.model import Catalog, load_catalog
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, parse
from beamfind.instruments._tek_scope import (
    _REPLY_SPACE,
    TekScope,
    _clean_text,
    _count,
    _unquoted,
    _upper,
    calibration,
)
from beamfind.instruments.base import ToolError
from beamfind.scope.base import unchanged
from beamfind.scope.driver import ScopeStatus, TimedScreenImage
from beamfind.scope.types import (
    PNG_SIGNATURE,
    LearnCheck,
    RawWaveform,
    SampleMeaning,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.transports.base import ContractViolation
from beamfind.workers import SequenceContext

_LEVELS = {"TTL": 1.4, "ECL": -1.3}  # what it can say in place of a number
# How a record names its mode in WFID (bench).
_WFID = re.compile(r"CH([1-4]), .*, ([0-9]+) POINTS, ([A-Z ]+) MODE")
_RECORD_MODES = {"SAMPLE": "sample", "AVERAGE": "average"}
# How often a restore sends what still differs, and how many settings its note names.
RESTORE_ROUNDS = 3
LEFT_SHOWN = 12
# Beamfind's own on every connection, and the run state, which a restore leaves stopped.
_NOT_COMPARED = (":HEADER", ":VERBOSE", ":ACQUIRE:STATE")


class TekTDSScope(TekScope):
    # The command whose reply is a record, for what's refused about one.
    transfer_command: ClassVar[str]
    # Whether an average has more than 8 bits.
    finer_average: ClassVar[bool] = True

    @abstractmethod
    def _picture(self, ctx: SequenceContext) -> dict[str, str]:
        """What a picture needs, by the catalog's names after ``image.``."""

    def _header_off(self, ctx: SequenceContext) -> None:
        """And every name spelled out, which ``WAVFrm?`` and ``SET?`` have anyway. Another
        program on the bus can have changed that since the last call."""
        super()._header_off(ctx)
        with ctx.framing():
            ctx.send("verbose", {"state": "ON"})

    # What a record needs

    # Whether RUN/STOP ran the scope continuously before Beamfind's Single.
    _ran_on = False

    def arm_single(self, ctx: SequenceContext) -> None:
        self._ran_on = self.stop_after(ctx) == "runstop"
        super().arm_single(ctx)

    def end_single(self, ctx: SequenceContext) -> None:
        """Here a Single stays in the Acquire menu, and the panel's RUN/STOP then takes one
        record and stops (user manual 070-9869-00, p. 3-36). This leaves the record and its
        count alone (bench)."""
        if self._ran_on:
            ctx.send("acquire.stopafter", {"mode": "RUNSTop"})
            self._ran_on = False

    def _refuse_modes(
        self, ctx: SequenceContext, modes: Sequence[tuple[str, str, str, str]]
    ) -> None:
        for entry, fine, what, how in modes:
            if (reply := _upper(ctx.query(entry))) not in fine.split():
                raise ToolError(
                    f"{what} (it reads {reply}); {unchanged(ctx)}",
                    unit=self.unit.name,
                    next_step=f"Send {how} with command_set, then take a new recording.",
                )

    # Waveform

    def _check_record(
        self, ch: str, fields: Mapping[str, str], *, points: int, width: int
    ) -> str:
        """Refuse a transfer that isn't the whole record of ``ch`` as asked, and say in
        which mode it was recorded."""

        def refuse(why: str) -> ToolError:
            return ToolError(
                f"{ch}'s recording {why}. Nothing was kept",
                unit=self.unit.name,
                command=self.transfer_command,
            )

        asked = {"BYT_NR": str(width), "ENCDG": "BIN", "BN_FMT": "RI", "BYT_OR": "MSB"}
        for field, value in asked.items():
            if _upper(fields[field]) != value:
                raise refuse(f"came with {field} {fields[field]}, not {value}")
        about = _unquoted(fields["WFID"]) or ""
        said = _WFID.fullmatch(about.upper())
        if said is None or f"CH{said[1]}" != ch:
            raise refuse(f"says that it is {about!r}")
        if not int(said[2]) == _count(fields["NR_PT"]) == points:
            raise refuse(
                f"has {said[2]} points, and {fields['NR_PT']} of them came. The record"
                f" length is {points} now, so it was changed since"
            )
        mode = _RECORD_MODES.get(said[3])
        if mode is None or _upper(fields["PT_FMT"]) != "Y":
            raise refuse(
                f"was made in {said[3].capitalize()} mode, and Beamfind reads Sample and"
                " Average"
            )
        return mode

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        p = raw.preamble
        for field, value in {"XUNIT": '"s"', "YUNIT": '"Volts"'}.items():
            if p.get(field) != value:
                raise ToolError(
                    f"{raw.channel}'s preamble {field} isn't {value}: {p.get(field)!r}",
                    unit=self.unit.name,
                )
        try:
            numbers = calibration(p)
        except ValueError as error:
            raise ToolError(
                f"{raw.channel}'s preamble {error}", unit=self.unit.name
            ) from error
        codes = np.frombuffer(raw.codes, dtype=f">i{raw.width}")
        if numbers["YMULT"] <= 0:  # 0 says that the scale isn't known
            raise ToolError(
                f"the scope doesn't know {raw.channel}'s volts in this record (YMULT is"
                f" {p['YMULT']}). Nothing was kept",
                unit=self.unit.name,
                next_step="Take a new recording.",
            )
        rails = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=numbers["XZERO"],
            dt=numbers["XINCR"],
            y_mult=numbers["YMULT"],
            y_off=numbers["YOFF"],
            y_zero=numbers["YZERO"],
            valid=validity(codes, rails=rails),
            provenance={
                "rails": list(rails),
                "width": raw.width,
                "bits": 8 * raw.width
                if raw.mode == "average" and self.finer_average
                else 8,
                "filter_hz": None,
                "wfid": _unquoted(p["WFID"]),
                "record_length": codes.size,
                "preamble": dict(p),
            },
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """25 codes are a division (bench), so the screen ends at 125. Where a signal is cut
        off nobody has measured: the last code on each side is taken as cut."""
        most = 127 * (256 if raw.width == 2 else 1)
        return SampleMeaning((-most, most), "V", None)

    def may_be_placeholder(self, waveform: Waveform) -> bool:
        """A channel turned on after the recording gives the lowest code throughout (bench)."""
        codes = waveform.codes
        return bool((codes >> 8 * (codes.itemsize - 1) == -128).all())

    # Setups

    def setup_text(self, ctx: SequenceContext) -> str:
        """``SET?``, about 6.5 kB in 2 to 4 s (bench). A menu title may hold a line feed."""
        try:
            text = ctx.query("setup.read").strip(_REPLY_SPACE)
        except ContractViolation as error:
            ctx.poison(str(error))
        if not _SETUP_START.match(text) or not _clean_text(text):
            ctx.poison(f"SET? didn't give the scope's settings: {text[:60]!r}")
        return text

    def learn_check(self, text: str) -> LearnCheck:
        """The saved text is only compared with the scope's settings, and never sent."""
        try:
            saved = split_setup(text)
        except ValueError as error:
            return LearnCheck(False, str(error), None, None)
        if ":ACQUIRE:MODE" not in saved:
            return LearnCheck(False, "it holds no TDS settings", None, None)
        return LearnCheck(True, None, text, None)

    def setup_send(self, ctx: SequenceContext, body: str) -> None:
        """Each setting that differs, by its own command, until none does or three rounds are
        over (bench). What the catalog has no command for stays as it is, and so does an input
        that was saved at 50 ohms, which only ``configure`` switches on.
        ``_restore_warnings`` names both."""
        self.stop(ctx)
        saved = split_setup(body)
        catalog = load_catalog(self.catalog_path())
        for _ in range(RESTORE_ROUNDS):
            now = split_setup(self.setup_text(ctx))
            forms = [
                (parsed.entry.id, parsed.args)
                for path in sorted(_different(saved, now), key=_restore_order)
                if (parsed := _as_command(catalog, path, saved[path])) is not None
                and parsed.args.get("ohms") != "FIFTY"
            ]
            if not forms:
                return
            for entry, args in forms:
                ctx.send(entry, args)

    def _restore_warnings(
        self, ctx: SequenceContext, check: LearnCheck, after: ScopeStatus
    ) -> list[str]:
        assert check.body is not None
        saved, now = split_setup(check.body), split_setup(self.setup_text(ctx))
        left = [
            f"{path[1:]} ({now[path]}, saved as {saved[path]})"
            for path in _different(saved, now)
        ]
        if not left:
            return []
        more = f" and {len(left) - LEFT_SHOWN} more" if len(left) > LEFT_SHOWN else ""
        ohms = f"{self.unit.name}_configure switches an input's 50 ohms on."
        note = (
            f"These settings still differ from the saved ones: {', '.join(left[:LEFT_SHOWN])}"
            f"{more}. Beamfind has no command for them, or the scope didn't take it. Set"
            " them at the scope."
        )
        return [note, ohms] if ":IMPEDANCE (" in str(left) else [note]

    # Screen

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """The scope has no PNG, so its bitmap becomes one. On a TDS 784C that
        takes 6 s, and a waiting Single goes on waiting (bench)."""
        wanted = self._picture(ctx)

        def settings() -> dict[str, str]:
            try:
                return {name: _upper(ctx.query(f"image.{name}")) for name in wanted}
            except ContractViolation as error:
                ctx.poison(str(error))

        before = settings()
        changed: dict[str, tuple[str, str]] = {}
        try:
            for name, value in wanted.items():
                if before[name] != value.upper():
                    ctx.send(f"image.{name}", {name: value})
                    changed[name] = (before[name], value.upper())
            if changed and settings() != {k: v.upper() for k, v in wanted.items()}:
                raise ToolError(
                    "couldn't confirm the picture's settings", unit=self.unit.name
                )
            running = self.poll_running(ctx)
            trigger = self.poll_trigger_state(ctx)
            taken = self.services.wall()
            try:
                png = png_of(ctx.request("image.capture", {"value": "STARt"}))
            except (ContractViolation, ValueError) as error:
                ctx.poison(f"the picture didn't come whole: {error}")
        finally:
            with ctx.cleanup():
                for name in changed:
                    ctx.send(f"image.{name}", {name: before[name]})
                put_back_ok = settings() == before
        return TimedScreenImage(png, changed, put_back_ok, running, trigger, taken)


_SETUP_START = re.compile(r":?[A-Z]+[0-9]*[: ]")
_SETTING = re.compile(r'(?:"[^"]*"|[^";])+')
_PATH = re.compile(r"(?::[A-Z][A-Z0-9_]*)+")


def split_values(reply: str) -> list[str]:
    """What stands between semicolons, but not between quotes."""
    return [each.strip(_REPLY_SPACE) for each in _SETTING.findall(reply)]


def split_setup(text: str) -> dict[str, str]:
    """``SET?``'s settings by full header. One without a leading colon goes on in the group of
    the one before it (TDS PM p. 2-6). ValueError for text in another form."""
    if text.count('"') % 2:
        raise ValueError("the setup leaves a quote open")
    found: dict[str, str] = {}
    group = ""
    for each in _SETTING.findall(text):
        header, _, value = each.strip(_REPLY_SPACE).partition(" ")
        path = header.upper() if header.startswith(":") else f"{group}:{header.upper()}"
        if not _PATH.fullmatch(path) or not value:
            raise ValueError(f"{each[:40]!r} isn't a setting")
        group = path.rpartition(":")[0]
        found[path] = value
    return found


def _numbers(value: str) -> list[float] | None:
    try:
        return [float(each) for each in value.split(",")]
    except ValueError:
        return None


def _different(saved: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The settings of both that aren't the same. After another record length the scope writes
    the same number in another form (bench), so numbers are compared as numbers."""
    return [
        path
        for path, value in saved.items()
        if path in now
        and path not in _NOT_COMPARED
        and value != now[path]
        and ((was := _numbers(value)) is None or was != _numbers(now[path]))
    ]


def _restore_order(path: str) -> int:
    """InstaVu switches other settings off, an offset's limit goes by the scale, and a scale
    moves the trigger's level (bench)."""
    if path == ":DISPLAY:MODE":
        return 0
    if path.endswith((":OFFSET", ":POSITION")):
        return 2
    return 3 if path.endswith(":LEVEL") else 1


def _as_command(catalog: Catalog, path: str, value: str) -> ParsedCommand | None:
    """The setting as a command of the catalog, or None if that has none for it."""
    level = _LEVELS.get(value.upper())
    said = value if level is None else str(level)
    number = _numbers(said)
    whole = f"{number[0]:g}" if number and len(number) == 1 else said  # such as 1.0E1
    for text in (said, {"0": "OFF", "1": "ON"}.get(said, said), whole):
        try:
            return parse(catalog, f"{path} {text}")
        except CommandRefused:
            continue
    return None


def png_of(bitmap: bytes) -> bytes:
    """A PNG of a bitmap with a table of colors, such as BMPCOLOR's 256. ValueError for any
    other, or one that isn't whole."""
    if len(bitmap) < 54 or bitmap[:2] != b"BM":
        raise ValueError("it isn't a bitmap")
    start, _, wide, high, _, bits, packed = struct.unpack_from("<IIiiHHI", bitmap, 10)
    if bits not in (1, 4, 8) or packed or not (0 < wide <= 4096 and 0 < high <= 4096):
        raise ValueError(f"it has {bits} bits a point and is {wide} by {high}")
    table = 4 << bits
    if start < 54 + table:
        raise ValueError(f"its points start at {start}, too early for its colors")
    # Both formats pack a row alike, but here each ends at a multiple of four bytes.
    used = (wide * bits + 7) // 8
    row = (used + 3) // 4 * 4
    colors = np.frombuffer(bitmap, np.uint8, table, start - table).reshape(-1, 4)
    points = np.frombuffer(bitmap, np.uint8, row * high, start).reshape(high, row)
    lines = np.zeros((high, used + 1), np.uint8)  # each begins with its filter, none
    lines[:, 1:] = points[::-1, :used]
    parts = (
        (b"IHDR", struct.pack(">IIBBBBB", wide, high, bits, 3, 0, 0, 0)),
        (b"PLTE", colors[:, 2::-1].tobytes()),
        (b"IDAT", zlib.compress(lines.tobytes())),
        (b"IEND", b""),
    )
    return PNG_SIGNATURE + b"".join(
        len(data).to_bytes(4) + kind + data + zlib.crc32(kind + data).to_bytes(4)
        for kind, data in parts
    )
