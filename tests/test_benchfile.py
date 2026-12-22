"""The bench-file writer (design §8): edits in place, the candidate checked as
``beamfindd --check`` checks it, the previous version kept, and the file replaced
durably, only if it is still what the service loaded or last wrote.

Each bench file lives alone in its own folder (``tmp_path/config``), so "no
temporary file left" is that folder holding the bench file and nothing else. Its
state directory and the service's drivers folder are elsewhere under ``tmp_path``.
``check`` is the real ``check_bench`` unless a test names another.
"""

import difflib
import errno
import hashlib
import json
import os
import stat
import tempfile
import tomllib
from functools import partial
from pathlib import Path

import pytest
import tomlkit

from beamfind.benchfile import (
    BenchFile,
    BenchFileChanged,
    BenchFileRefused,
    Candidate,
    RenamedButUnfinished,
    set_limits,
    set_wiring,
)
from beamfind.config import BenchConfig, load_bench
from beamfind.daemon import check_bench

EXAMPLE = Path(__file__).parents[1] / "deploy" / "bench.example.toml"
# Several hand edits below change CH2's 6 V limit in this fixture.
FIXTURE = Path(__file__).parent / "fixtures" / "bench.toml"
# An operation ID as the journal makes them (a UUID).
OP_ID = "019b1c2e-4f5a-7b6c-8d7e-0f1a2b3c4d5e"
# 2026-12-14T09:30:05Z: the history file's name says so.
WALL = 1797240605.0
HISTORY_NAME = f"20261214T093005Z-{OP_ID}.toml"
UNIT = """\
[units.supply]
driver = "keithley2230"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-09
"""
DROP_IN = '''\
from beamfind.instruments.keithley2230 import Keithley2230


class Bench2230(Keithley2230):
    """The 2230's driver under another model name, as a drop-in file."""

    model = "dropin2230"
'''


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_bench(tmp_path: Path, body: str | None = None) -> Path:
    """``body`` (by default the fixture) as ``tmp_path/config/bench.toml``, with its
    state_dir at ``tmp_path/state``."""
    folder = tmp_path / "config"
    folder.mkdir(exist_ok=True)
    path = folder / "bench.toml"
    head = f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n\n"
    path.write_text(head + (FIXTURE.read_text() if body is None else body))
    return path


def make_bench_file(path: Path, tmp_path: Path, **kwargs) -> BenchFile:
    """A writer for ``path``, as the service builds it, having loaded the file."""
    kwargs.setdefault(
        "check", partial(check_bench, drivers_dir=tmp_path / "instruments")
    )
    bench_file = BenchFile(path, tmp_path / "state", wall=lambda: WALL, **kwargs)
    bench_file.loaded(path.read_bytes())
    return bench_file


def lower_ch1(doc: tomlkit.TOMLDocument) -> None:
    set_limits(doc, "supply", "CH1", {"volts": 5.0})


def anything(in_force: BenchConfig, candidate: BenchConfig) -> str | None:
    return None


def prepare(bench_file: BenchFile, edit=lower_ch1, *, allowed=anything) -> Candidate:
    in_force = load_bench(bench_file.path)
    return bench_file.prepare("limits_lower", edit, in_force=in_force, allowed=allowed)


def ignore(config: BenchConfig) -> None:
    pass


def beside(path: Path) -> list[str]:
    """What the bench file's folder holds."""
    return sorted(p.name for p in path.parent.iterdir())


def history(tmp_path: Path) -> list[str]:
    folder = tmp_path / "state" / "bench-history"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def changed_lines(before: str, after: str) -> list[str]:
    """The lines that differ, as difflib's ``-`` and ``+`` lines."""
    return [
        line
        for line in difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm="", n=0
        )
        if line[:1] in "-+" and not line.startswith(("---", "+++"))
    ]


def limits(text: str) -> dict:
    return tomllib.loads(text)["units"]["supply"]["limits"]


# Editing in place

HAND_WRITTEN = """\
# The bench by the window.   Spacing kept as written.


[units.supply]      # the 2230
driver="keithley2230"
  usb_serial = "1234567"
instrument_serial =   "1234567"
wiring_date=2026-12-09


[units.supply.limits]
  CH1={volts=12.0,amps=1.0}     # the motor board
CH2 = { volts = 6.0,   amps = 0.1 }

# CH3 drives nothing yet.
CH3 = { volts = 0.0, amps = 0.1 }
"""


@pytest.mark.parametrize("which", ["the example", "hand-written"])
def test_round_trip_changes_only_edited_lines(which):
    """Design §8: comments and layout are kept, and only the edited value's line
    changes, whatever CH1's spelling in the example."""
    text = EXAMPLE.read_text() if which == "the example" else HAND_WRITTEN
    doc = tomlkit.parse(text)
    set_limits(doc, "supply", "CH1", {"volts": 5.0})
    after = tomlkit.dumps(doc)

    changed = changed_lines(text, after)
    assert [line[0] for line in changed] == ["-", "+"]
    expected = tomllib.loads(text)
    expected["units"]["supply"]["limits"]["CH1"]["volts"] = 5.0
    assert tomllib.loads(after) == expected
    if which == "hand-written":
        assert changed == [
            "-  CH1={volts=12.0,amps=1.0}     # the motor board",
            "+  CH1={volts=5.0,amps=1.0}     # the motor board",
        ]


STYLES = {
    "inline tables": (
        """
[units.supply.limits]
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }
CH1 = { volts = 12.0, amps = 1.0 }  # the load
CH2 = { volts = 6.0, amps = 0.1 }
CH3 = { volts = 0.0, amps = 0.1 }
""",
        "CH2 = { volts = 6.0, amps = 0.1 }\n",
        "CH2 = { volts = 5.0, amps = 0.05 }\n",
    ),
    "sub-tables": (
        """
[units.supply.limits]
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }
[units.supply.limits.CH1]
volts = 12.0  # the load
amps = 1.0

[units.supply.limits.CH2]
volts = 6.0   # the scope
amps = 0.1

[units.supply.limits.CH3]
volts = 0.0
amps = 0.1
""",
        "volts = 6.0   # the scope\namps = 0.1\n",
        "volts = 5.0   # the scope\namps = 0.05\n",
    ),
    "dotted keys": (
        """
[units.supply.limits]
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }
CH1.volts = 12.0  # the load
CH1.amps = 1.0
CH2.volts = 6.0
CH2.amps = 0.1
CH3.volts = 0.0
CH3.amps = 0.1
""",
        "CH2.volts = 6.0\nCH2.amps = 0.1\n",
        "CH2.volts = 5.0\nCH2.amps = 0.05\n",
    ),
    "dotted keys in the unit's table": (
        """limits.CH1 = { volts = 12.0, amps = 1.0 }
limits.CH2.volts = 6.0
limits.CH2.amps = 0.1
limits."V1+V2" = { volts = 0, amps = 0 }
limits."I1+I2" = { volts = 0, amps = 0 }
limits.CH3 = { volts = 0.0, amps = 0.1 }
""",
        "limits.CH2.volts = 6.0\nlimits.CH2.amps = 0.1\n",
        "limits.CH2.volts = 5.0\nlimits.CH2.amps = 0.05\n",
    ),
}


@pytest.mark.parametrize("style", STYLES)
def test_writer_edits_every_table_style(tmp_path, style):
    """Review Focus 2: limits written as inline tables, sub-tables or dotted keys
    are each edited where they are, and load to the new values."""
    limits_text, old, new = STYLES[style]
    path = write_bench(tmp_path, UNIT + limits_text)
    original = path.read_text()
    assert original.count(old) == 1
    bench_file = make_bench_file(path, tmp_path)

    def edit(doc):
        set_limits(doc, "supply", "CH2", {"volts": 5.0, "amps": 0.05})

    written = bench_file.commit(prepare(bench_file, edit), OP_ID, publish=ignore)

    assert path.read_text() == original.replace(old, new)
    assert limits(path.read_text())["CH2"] == {"volts": 5.0, "amps": 0.05}
    assert written.config == load_bench(path)


CAP_ADDED = {
    "inline tables": (
        "-CH3 = { volts = 0.0, amps = 0.1 }",
        "+CH3 = { volts = 0.0, amps = 0.1, supply_volts_cap = true }",
    ),
    "sub-tables": ("+supply_volts_cap = true",),
    "dotted keys": ("+CH3.supply_volts_cap = true",),
    "dotted keys in the unit's table": (
        "-limits.CH3 = { volts = 0.0, amps = 0.1 }",
        "+limits.CH3 = { volts = 0.0, amps = 0.1, supply_volts_cap = true }",
    ),
}


@pytest.mark.parametrize("style", STYLES)
def test_new_cap_key_is_added(style):
    """A cap key the channel's table doesn't have is added to that table, in its
    style (the document only: today's schema has no cap keys to check)."""
    text = UNIT + STYLES[style][0]
    doc = tomlkit.parse(text)
    set_limits(doc, "supply", "CH3", {"supply_volts_cap": True})
    after = tomlkit.dumps(doc)

    assert changed_lines(text, after) == list(CAP_ADDED[style])
    assert limits(after) == limits(text) | {
        "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True}
    }


def test_set_limits_refuses_a_channel_the_file_lacks():
    doc = tomlkit.parse(UNIT + STYLES["inline tables"][0])
    for unit, channel in (("supply", "CH4"), ("meter", "CH1")):
        with pytest.raises(BenchFileRefused) as refused:
            set_limits(doc, unit, channel, {"volts": 1.0})
        assert f"{unit} {channel}" in str(refused.value)


def test_set_wiring_edits_in_place():
    """Wiring is edited on its line, a channel without wiring gets a key, a unit
    without a wiring table gets one, and the text is escaped: it adds no key."""
    text = UNIT + '\n[units.supply.wiring]\nCH1 = "10 Ω load"   # measured\n'
    doc = tomlkit.parse(text)
    set_wiring(doc, "supply", "CH1", "12 V motor driver board")
    set_wiring(doc, "supply", "CH2", 'scope "CH2" \\ x\nCH3 = "added"')
    after = tomlkit.dumps(doc)
    assert changed_lines(text, after) == [
        '-CH1 = "10 Ω load"   # measured',
        '+CH1 = "12 V motor driver board"   # measured',
        '+CH2 = "scope \\"CH2\\" \\\\ x\\nCH3 = \\"added\\""',
    ]
    assert tomllib.loads(after)["units"]["supply"]["wiring"] == {
        "CH1": "12 V motor driver board",
        "CH2": 'scope "CH2" \\ x\nCH3 = "added"',
    }

    bare = tomlkit.parse(UNIT)
    set_wiring(bare, "supply", "CH3", "nothing")
    assert tomllib.loads(tomlkit.dumps(bare))["units"]["supply"]["wiring"] == {
        "CH3": "nothing"
    }
    with pytest.raises(BenchFileRefused):
        set_wiring(bare, "meter", "CH1", "nothing")

    inline = '[units]\nsupply = { wiring_date = 2026-12-09, driver = "keithley2230" }\n'
    doc = tomlkit.parse(inline)
    set_wiring(doc, "supply", "CH1", "nothing")
    after = tomlkit.dumps(doc)
    assert tomllib.loads(after)["units"]["supply"]["wiring"] == {"CH1": "nothing"}
    assert after.endswith(' wiring = {CH1 = "nothing"} }\n')

    root = tomlkit.parse('units = { supply.driver = "keithley2230" }\n')
    set_wiring(root, "supply", "CH1", "nothing")
    assert tomllib.loads(tomlkit.dumps(root))["units"]["supply"] == {
        "driver": "keithley2230",
        "wiring": {"CH1": "nothing"},
    }


DOTTED_UNITS = {
    "the root": (
        """units.supply.driver = "keithley2230"
units.supply.usb_serial = "1234567"
units.supply.instrument_serial = "1234567"
units.supply.wiring_date = 2026-12-09
units.supply.limits.CH1.volts = 12.0
units.supply.limits.CH1.amps = 1.0
units.supply.limits.CH2.volts = 6.0
units.supply.limits."V1+V2" = { volts = 0, amps = 0 }
units.supply.limits."I1+I2" = { volts = 0, amps = 0 }
units.supply.limits.CH2.amps = 0.1
""",
        'units.supply.wiring.CH1 = "scope"',
    ),
    "the units table": (
        """[units]
supply.driver = "keithley2230"
supply.usb_serial = "1234567"
supply.instrument_serial = "1234567"
supply.wiring_date = 2026-12-09
supply.limits.CH1 = { volts = 12.0, amps = 1.0 }
supply.limits."V1+V2" = { volts = 0, amps = 0 }
supply.limits."I1+I2" = { volts = 0, amps = 0 }
supply.limits.CH2 = { volts = 6.0, amps = 0.1 }
""",
        'supply.wiring.CH1 = "scope"',
    ),
}


@pytest.mark.parametrize("where", DOTTED_UNITS)
def test_set_wiring_on_a_unit_of_dotted_keys(tmp_path, where):
    """A unit written as dotted keys gets its wiring as one more dotted key in the
    same table, never a table header among its keys."""
    body, added = DOTTED_UNITS[where]
    path = write_bench(tmp_path, body)
    original = path.read_text()
    bench_file = make_bench_file(path, tmp_path)

    def edit(doc):
        set_wiring(doc, "supply", "CH1", "scope")

    bench_file.commit(prepare(bench_file, edit), OP_ID, publish=ignore)
    assert changed_lines(original, path.read_text()) == [f"+{added}"]
    assert load_bench(path).units["supply"].wiring == {"CH1": "scope"}


SUPPLY_LIMITS = """\
[units.supply.limits]
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }
CH1 = { volts = 12.0, amps = 1.0 }
CH2 = { volts = 6.0, amps = 0.1 }
"""
SPARE = (
    (UNIT + "\n" + SUPPLY_LIMITS)
    .replace("supply", "spare")
    .replace("1234567", "7654321")
)
SPLIT_UNITS = {
    "its limits first": (f"{SUPPLY_LIMITS}\n{UNIT}", 'wiring.CH1 = "scope"'),
    "another unit between": (
        f"{UNIT}\n{SPARE}\n{SUPPLY_LIMITS}",
        'wiring.CH1 = "scope"',
    ),
    "dotted keys after its limits": (
        SUPPLY_LIMITS
        + "\n[units]\n"
        + "".join(f"supply.{line}" for line in UNIT.splitlines(keepends=True)[1:]),
        'supply.wiring.CH1 = "scope"',
    ),
}


@pytest.mark.parametrize("layout", SPLIT_UNITS)
def test_set_wiring_on_a_unit_split_across_the_file(tmp_path, layout):
    """A unit whose keys and limits sit apart in the file, in either order or with
    another unit between, gets its wiring in the table that holds the unit's own
    keys: one more line, and the file loads as before plus the wiring."""
    body, added = SPLIT_UNITS[layout]
    path = write_bench(tmp_path, body)
    original = path.read_text()
    bench_file = make_bench_file(path, tmp_path)

    def edit(doc):
        set_wiring(doc, "supply", "CH1", "scope")

    bench_file.commit(prepare(bench_file, edit), OP_ID, publish=ignore)
    assert changed_lines(original, path.read_text()) == [f"+{added}"]
    expected = tomllib.loads(original)
    expected["units"]["supply"]["wiring"] = {"CH1": "scope"}
    assert tomllib.loads(path.read_text()) == expected


INLINE_UNITS = """\
[units]
spare = { driver = "keithley2230", usb_serial = "7654321", instrument_serial = "7654321", limits = { CH1 = { volts = 5.0, amps = 0.1 }, CH2 = { volts = 5.0, amps = 0.1 }, "V1+V2" = { volts = 0, amps = 0 }, "I1+I2" = { volts = 0, amps = 0 } }, wiring_date = 2026-12-09 }
supply = { driver = "keithley2230", usb_serial = "1234567", instrument_serial = "1234567", wiring_date = 2026-12-09, limits = { CH1 = { volts = 12.0, amps = 1.0 }, CH2 = { volts = 6.0, amps = 0.1 }, "V1+V2" = { volts = 0, amps = 0 }, "I1+I2" = { volts = 0, amps = 0 } } }
"""


def test_an_edit_keeps_every_line_it_doesnt_touch(tmp_path):
    """tomlkit drops the space after a date in an inline table whenever it writes
    the document out; a line the edit doesn't touch is kept as the file has it."""
    path = write_bench(tmp_path, INLINE_UNITS)
    original = path.read_text()
    bench_file = make_bench_file(path, tmp_path)
    bench_file.commit(prepare(bench_file), OP_ID, publish=ignore)
    assert path.read_text() == original.replace("volts = 12.0", "volts = 5.0")


def test_a_round_trip_that_moves_lines_is_refused(tmp_path, monkeypatch):
    """If the TOML library's own round trip changed the file's lines, which lines
    the edit touched can't be told apart, so the change is refused, never written
    with lines rewritten."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    bench_file = make_bench_file(path, tmp_path)
    dumps = tomlkit.dumps
    monkeypatch.setattr(tomlkit, "dumps", lambda doc: dumps(doc) + "\n")
    with pytest.raises(BenchFileRefused) as refused:
        prepare(bench_file)
    assert "lines" in str(refused.value)
    assert path.read_bytes() == original
    assert beside(path) == ["bench.toml"]


# Hand edits and the hash


def test_refuses_a_changed_file(tmp_path):
    """Design §8: a hand edit since the service loaded the file refuses every
    change through Beamfind until a restart loads it."""
    path = write_bench(tmp_path)
    bench_file = make_bench_file(path, tmp_path)
    assert bench_file.unchanged()
    hand_edited = path.read_text().replace("volts = 6.0", "volts = 7.0")
    path.write_text(hand_edited)

    assert not bench_file.unchanged()
    with pytest.raises(BenchFileChanged) as refused:
        prepare(bench_file)
    assert str(path) in str(refused.value)
    assert "beamfind restart" in str(refused.value)
    assert path.read_text() == hand_edited
    assert beside(path) == ["bench.toml"]
    # A writer never told what the service loaded has nothing to compare with.
    untold = BenchFile(path, tmp_path / "state", check=check_bench, wall=lambda: WALL)
    assert not untold.unchanged()
    with pytest.raises(BenchFileChanged):
        prepare(untold)


@pytest.mark.parametrize(
    "when", ["after prepare", "inside check", "while the new file is written"]
)
def test_hash_rechecked_just_before_the_rename(tmp_path, monkeypatch, when):
    """Design §8: the file's hash on disk is checked again under the file lock
    just before the rename, so a hand edit made at any point is kept."""
    path = write_bench(tmp_path)
    hand_edited = path.read_text().replace("volts = 6.0", "volts = 7.0")

    def check(candidate: Path) -> BenchConfig:
        checked = check_bench(candidate, drivers_dir=tmp_path / "instruments")
        if when == "inside check":
            path.write_text(hand_edited)
        return checked

    bench_file = make_bench_file(path, tmp_path, check=check)
    candidate = prepare(bench_file)
    if when == "after prepare":
        path.write_text(hand_edited)
    elif when == "while the new file is written":
        real_fsync = os.fsync

        def fsync(fd: int) -> None:
            real_fsync(fd)
            # The new file is beside the bench file: edit the bench file by hand
            # once it is there.
            if beside(path) != ["bench.toml"] and path.read_text() != hand_edited:
                path.write_text(hand_edited)

        monkeypatch.setattr(os, "fsync", fsync)

    with pytest.raises(BenchFileChanged):
        bench_file.commit(candidate, OP_ID, publish=ignore)
    assert path.read_text() == hand_edited
    assert beside(path) == ["bench.toml"]
    assert history(tmp_path) == []
    assert not bench_file.unchanged()


@pytest.mark.parametrize("when", ["after prepare", "after the last resolve"])
def test_a_link_pointed_elsewhere_is_not_written_through(tmp_path, monkeypatch, when):
    """Not even when the other file holds the same bytes. The last look before the
    rename ends at the bench path itself, so it sees a link pointed elsewhere just
    after the path was resolved."""
    path = write_bench(tmp_path)
    first = path.rename(tmp_path / "first.toml")
    original = first.read_bytes()
    second = tmp_path / "second.toml"
    second.write_bytes(original)
    path.symlink_to(first)
    bench_file = make_bench_file(path, tmp_path)
    candidate = prepare(bench_file)

    def point_elsewhere() -> None:
        path.unlink()
        path.symlink_to(second)

    resolved, unmoved = bench_file._resolved, bench_file._unmoved

    def last_resolve() -> Path:
        found = resolved()
        point_elsewhere()
        return found

    def last_look(seen) -> None:
        monkeypatch.setattr(bench_file, "_resolved", last_resolve)
        unmoved(seen)

    if when == "after prepare":
        point_elsewhere()
    else:
        monkeypatch.setattr(bench_file, "_unmoved", last_look)
    with pytest.raises(BenchFileChanged):
        bench_file.commit(candidate, OP_ID, publish=ignore)
    assert path.readlink() == second
    assert first.read_bytes() == second.read_bytes() == original


@pytest.mark.parametrize("change", ["made private", "edited"])
def test_a_change_at_the_last_moment_is_kept(tmp_path, monkeypatch, change):
    """The file's identity is compared, mode and times included: a mode changed while
    the new file is written, or an edit of the same length after the final read."""
    path = write_bench(tmp_path)
    path.chmod(0o640)
    original = path.read_bytes()
    edited = original.replace(b"volts = 6.0", b"volts = 7.0")
    bench_file = make_bench_file(path, tmp_path)
    candidate = prepare(bench_file)
    real_fsync, unmoved = os.fsync, bench_file._unmoved

    def fsync(fd: int) -> None:
        real_fsync(fd)
        path.chmod(0o600)

    def last_look(seen) -> None:
        path.write_bytes(edited)
        unmoved(seen)

    if change == "made private":
        monkeypatch.setattr(os, "fsync", fsync)
    else:
        monkeypatch.setattr(bench_file, "_unmoved", last_look)
    with pytest.raises(BenchFileChanged):
        bench_file.commit(candidate, OP_ID, publish=ignore)
    assert path.read_bytes() == (edited if change == "edited" else original)
    mode = 0o600 if change == "made private" else 0o640
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert beside(path) == ["bench.toml"]


def test_a_candidate_from_before_another_write_is_refused(tmp_path):
    """Two changes prepared from one file (two units, say): once one is written,
    the other was checked against bytes that are gone, so it is refused."""
    path = write_bench(tmp_path)
    bench_file = make_bench_file(path, tmp_path)

    def lower_ch2(doc):
        set_limits(doc, "supply", "CH2", {"volts": 3.0})

    first, second = prepare(bench_file), prepare(bench_file, lower_ch2)
    bench_file.commit(first, OP_ID, publish=ignore)
    with pytest.raises(BenchFileChanged) as refused:
        bench_file.commit(
            second, "019b1c2e-4f5a-7b6c-8d7e-0f1a2b3c4d5f", publish=ignore
        )
    assert "make the change again" in str(refused.value)
    assert path.read_bytes() == first.text
    assert history(tmp_path) == [HISTORY_NAME]
    assert beside(path) == ["bench.toml"]
    assert bench_file.unchanged()


# Checking the candidate


def test_failing_candidate_never_written(tmp_path):
    """A candidate that would fail beamfindd --check (CH1 above its 30 V rating) is
    refused, naming the field and the bench file, and nothing is written."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    checked = []

    def check(candidate: Path) -> BenchConfig:
        checked.append(candidate)
        return check_bench(candidate, drivers_dir=tmp_path / "instruments")

    bench_file = make_bench_file(path, tmp_path, check=check)

    def too_high(doc):
        set_limits(doc, "supply", "CH1", {"volts": 99.0})

    with pytest.raises(BenchFileRefused) as refused:
        prepare(bench_file, too_high)
    message = str(refused.value)
    assert "CH1" in message
    assert "99" in message
    assert str(path) in message
    assert "can't start" not in message  # a write refusal, not a start-up error
    [candidate] = checked
    assert candidate.parent == path.parent  # beside the bench file
    assert str(candidate) not in message
    assert path.read_bytes() == original
    assert beside(path) == ["bench.toml"]
    assert bench_file.unchanged()


def test_allowed_compares_with_the_config_in_force(tmp_path):
    """``allowed`` is given the configuration in memory, never one re-read from
    disk, and the checked candidate; a reason from it refuses."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    bench_file = make_bench_file(path, tmp_path)
    in_force = load_bench(path)
    seen = []

    def allowed(before: BenchConfig, after: BenchConfig) -> str | None:
        seen.append((before, after))
        return None

    candidate = bench_file.prepare(
        "limits_lower", lower_ch1, in_force=in_force, allowed=allowed
    )
    assert len(seen) == 1
    assert seen[0][0] is in_force
    assert seen[0][1] is candidate.config

    def refuse(before: BenchConfig, after: BenchConfig) -> str | None:
        return "only CH2 may change"

    with pytest.raises(BenchFileRefused, match="^only CH2 may change$"):
        bench_file.prepare("limits_lower", lower_ch1, in_force=in_force, allowed=refuse)
    assert path.read_bytes() == original
    assert beside(path) == ["bench.toml"]


# Committing


def test_written_hash_is_recorded(tmp_path):
    """After its own write the service's file is the new one: unchanged() holds,
    and the next change goes ahead from it."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    bench_file = make_bench_file(path, tmp_path)
    candidate = prepare(bench_file)
    published = []

    written = bench_file.commit(candidate, OP_ID, publish=published.append)

    assert path.read_bytes() == candidate.text
    assert written.sha256_before == sha256(original)
    assert written.sha256_after == sha256(path.read_bytes())
    assert written.config is candidate.config
    assert published == [candidate.config]
    assert written.history == tmp_path / "state" / "bench-history" / HISTORY_NAME
    assert bench_file.unchanged()

    def raise_ch2(doc):
        set_limits(doc, "supply", "CH2", {"volts": 9.0})

    second = bench_file.commit(
        prepare(bench_file, raise_ch2),
        "019b1c2e-4f5a-7b6c-8d7e-0f1a2b3c4d5f",
        publish=ignore,
    )
    assert second.sha256_before == written.sha256_after
    assert limits(path.read_text())["CH1"]["volts"] == 5.0
    assert limits(path.read_text())["CH2"]["volts"] == 9.0


def test_symlink_is_written_through(tmp_path):
    """Design §8: a bench file that is a symbolic link stays one; its target gets
    the new text."""
    real = tmp_path / "real"
    real.mkdir()
    target = write_bench(tmp_path).rename(real / "bench.toml")
    path = tmp_path / "config" / "bench.toml"
    path.symlink_to(target)
    checked = []

    def check(candidate: Path) -> BenchConfig:
        checked.append(candidate.parent)
        return check_bench(candidate, drivers_dir=tmp_path / "instruments")

    bench_file = make_bench_file(path, tmp_path, check=check)
    candidate = prepare(bench_file)
    assert checked == [real]  # checked beside the target, not the link

    bench_file.commit(candidate, OP_ID, publish=ignore)
    assert path.is_symlink()
    assert path.readlink() == target
    assert target.read_bytes() == candidate.text
    assert sorted(p.name for p in real.iterdir()) == ["bench.toml"]
    assert beside(path) == ["bench.toml"]
    assert bench_file.unchanged()


@pytest.mark.parametrize("mode", [0o640, 0o660], ids=oct)
def test_mode_is_kept(tmp_path, mode):
    """The new file keeps the old one's mode, whatever the umask."""
    path = write_bench(tmp_path)
    path.chmod(mode)
    bench_file = make_bench_file(path, tmp_path)
    bench_file.commit(prepare(bench_file), OP_ID, publish=ignore)
    assert stat.S_IMODE(path.stat().st_mode) == mode


def test_history_is_a_copy(tmp_path, monkeypatch):
    """The previous version is copied into bench-history, named by time and
    operation ID, for its owner only. It isn't moved there: the state directory
    may be on another filesystem."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    bench_file = make_bench_file(path, tmp_path)
    real_replace = os.replace

    def replace(src, dst) -> None:
        if Path(dst).is_relative_to(tmp_path / "state"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    written = bench_file.commit(prepare(bench_file), OP_ID, publish=ignore)
    assert history(tmp_path) == [HISTORY_NAME]
    assert written.history.read_bytes() == original
    assert stat.S_IMODE(written.history.stat().st_mode) == 0o600


def test_durable(tmp_path, monkeypatch):
    """Design §8: the new file is synced before the rename, and its folder after it,
    before the new configuration is published. The history folder's own entry is
    synced before the rename, though here an earlier try made that folder and then
    failed."""
    path = write_bench(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    bench_file = make_bench_file(path, tmp_path)
    candidate = prepare(bench_file)
    events = []
    failing = [True]
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        inode = os.fstat(fd).st_ino
        events.append(("fsync", inode))
        if inode == state.stat().st_ino and failing:
            failing.clear()
            raise OSError(errno.EIO, "Input/output error")
        real_fsync(fd)

    def replace(src, dst, **kwargs) -> None:
        events.append(("replace", Path(dst)))
        real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError):
        bench_file.commit(candidate, OP_ID, publish=ignore)
    events.clear()
    bench_file.commit(candidate, OP_ID, publish=lambda config: events.append("publish"))

    def when(folder: Path) -> int:
        return events.index(("fsync", folder.stat().st_ino))

    renamed = events.index(("replace", path))
    assert max(when(state), when(path)) < renamed
    assert renamed < when(path.parent) < events.index("publish")


@pytest.mark.parametrize("failing", ["writing the new file", "the rename"])
def test_failures_before_the_rename_leave_the_file_as_it_was(
    tmp_path, monkeypatch, failing
):
    """An OSError before the rename (a full disk, say) leaves the bench file as it
    was, with no new file beside it and no history copy."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    called = []
    bench_file = make_bench_file(path, tmp_path, on_rename=called.append)
    candidate = prepare(bench_file)
    if failing == "writing the new file":
        new_files = []
        real_mkstemp, real_write = tempfile.mkstemp, os.write

        def mkstemp(*args, **kwargs):
            fd, name = real_mkstemp(*args, **kwargs)
            new_files.append(fd)
            return fd, name

        def write(fd: int, data) -> int:
            if fd in new_files:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(fd, data)

        monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
        monkeypatch.setattr(os, "write", write)
    else:

        def replace(src, dst, **kwargs) -> None:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(OSError):
        bench_file.commit(
            candidate,
            OP_ID,
            publish=called.append,
            replaced=lambda: called.append("replaced"),
        )
    assert path.read_bytes() == original
    assert beside(path) == ["bench.toml"]
    assert history(tmp_path) == []
    assert called == []
    assert bench_file.unchanged()


AFTER_THE_RENAME = ["the kill-after hook", "the folder's sync", "on_rename", "publish"]


@pytest.mark.parametrize("failing", AFTER_THE_RENAME)
def test_after_the_rename_failures_are_reported(tmp_path, monkeypatch, failing):
    """Once the rename has happened, any later failure is RenamedButUnfinished
    (the caller freezes the service), even one whose message can't be formatted;
    the new file stays in place, and the new hash isn't recorded, so the writer
    refuses until a restart too."""
    path = write_bench(tmp_path)

    class Unformattable(RuntimeError):
        def __str__(self) -> str:
            raise RuntimeError("its message can't be formatted")

    def fail(*args) -> None:
        raise Unformattable(f"{failing} failed")

    bench_file = make_bench_file(
        path,
        tmp_path,
        on_rename=fail if failing == "on_rename" else lambda op_id: None,
        kill_after_rename=failing == "the kill-after hook",
    )
    candidate = prepare(bench_file)
    publish = fail if failing == "publish" else ignore
    if failing == "the kill-after hook":

        def kill(pid: int, signum: int) -> None:
            raise PermissionError(errno.EPERM, "Operation not permitted")

        monkeypatch.setattr(os, "kill", kill)
    elif failing == "the folder's sync":
        real_fsync = os.fsync
        folder = path.parent.stat()

        def fsync(fd: int) -> None:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (folder.st_dev, folder.st_ino):
                raise OSError(errno.EIO, "Input/output error")
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", fsync)

    told = []
    with pytest.raises(RenamedButUnfinished):
        bench_file.commit(
            candidate,
            OP_ID,
            publish=publish,
            replaced=lambda: told.append(path.read_bytes()),
        )
    # The caller learned of the rename before the step that failed.
    assert told == [candidate.text]
    assert path.read_bytes() == candidate.text
    assert beside(path) == ["bench.toml"]
    assert history(tmp_path) == [HISTORY_NAME]
    assert not bench_file.unchanged()
