"""The driver base, the tool decorator and the loader (Design 6, 7, 9.1 and 13).

A tool's effect class comes only from its ``@tool`` declaration, and everything that
follows from it (read-only, the user-interaction mark, the units it writes) is
derived from that. A malformed drop-in driver fails at load, loudly, and registers
nothing.
"""

import functools
import inspect
import math
import re
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, make_dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from conftest import FakeClock, FakeDriver, FakeSysfs, FakeTransport, ScriptedDevice
from pydantic import BaseModel, RootModel, ValidationError

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.config import SERIAL_FIELDS, ChannelLimit, ConfigError
from beamfind.effects import Effect
from beamfind.generator.types import SignalChange
from beamfind.instruments import base, loader
from beamfind.instruments.base import (
    CATALOG_DIR,
    IDENTITY_NEXT_STEP,
    CallContext,
    Driver,
    Identity,
    IdentitySequence,
    ModelRow,
    SafeReport,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
    check_driver,
    tool,
    tool_effects,
)
from beamfind.instruments.loader import load_drivers
from beamfind.journal import Journal
from beamfind.limits import FieldKind, LimitField, LimitsModel
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports import discovery
from beamfind.transports import open as opening
from beamfind.transports.base import AmbiguousIO, TransportError
from beamfind.transports.discovery import find_usbtmc
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.workers import Authority, Health, InstrumentWorker, UnitState

pytestmark = pytest.mark.anyio

IDN = "Keithley instruments, 2230-30-1, 1234567, 1.15-1.03"
PSU_ROW = ModelRow(
    "Keithley instruments", "2230-30-1", "2230", True, frozenset({"1.15-1.03"})
)
WORKERS = Path(__file__).parents[2] / "src" / "beamfind" / "workers.py"


class NoArgs(ToolInput):
    pass


class Setpoint(ToolInput):
    volts: float


class Reading(ToolResult):
    volts: float | None = None


class Psu(Driver):
    """A driver for these tests, with a tool of each effect but FORBIDDEN."""

    model = "testpsu"
    models = (PSU_ROW,)
    vid = "05e6"
    catalog_file = "keithley2230.json"
    family_label = "test PSU"
    checked_text = "a 2230-30-1 on firmware 1.15-1.03"
    untested_sentence = "It should work."

    @tool(name="status", title="Status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: NoArgs) -> Reading:
        """Reads the supply."""
        return Reading(volts=1.0)

    @tool(name="configure", title="Configure", effect=Effect.CONFIGURE)
    async def configure(self, call: CallContext, args: Setpoint) -> Reading:
        """Sets a setpoint with the output off."""
        return Reading(volts=args.volts)

    @tool(name="output_on", title="Output on", effect=Effect.ENERGIZE)
    async def output_on(self, call: CallContext, args: NoArgs) -> Reading:
        """Turns the output on."""
        return Reading()

    @tool(name="setup_save", title="Save a setup", effect=Effect.DESTRUCTIVE)
    async def setup_save(self, call: CallContext, args: NoArgs) -> Reading:
        """Saves a setup over a slot."""
        return Reading()


class Recording:
    """Stands in for a SequenceContext: records every call that could reach the
    instrument; ``replies`` answers queries by entry ID."""

    def __init__(self, replies: dict[str, str] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[tuple] = []
        self.unit = UnitState("supply")

    def query(self, entry_id: str, args: dict | None = None) -> str:
        self.calls.append(("query", entry_id))
        return self.replies[entry_id]

    def send(self, entry_id: str, args: dict | None = None) -> None:
        self.calls.append(("send", entry_id))

    def direct(self, parsed) -> None:
        self.calls.append(("direct", parsed.text))

    def commit(self, *args) -> str:
        self.calls.append(("commit",))
        return "op"

    @property
    def transport(self):
        self.calls.append(("transport",))

    @contextmanager
    def cleanup(self):
        yield


class Framed(Psu):
    """An output-bearing driver whose write framing enters remote and returns to
    local; ``begin_write``'s result says whether it was turning off."""

    model = "framed"
    output_bearing = True

    def begin_write(self, ctx, *, turning_off: bool = False) -> list[str]:
        ctx.send("system.remote")
        return [f"turning_off={turning_off}"]

    def end_write(self, ctx) -> None:
        ctx.send("system.local")

    def make_safe(self, ctx) -> SafeReport:
        return SafeReport(unit=self.unit.name, outputs={})

    def emergency_off(self, ctx) -> SafeReport:
        return SafeReport(unit=self.unit.name, outputs={})

    def snapshot(self, ctx) -> dict:
        return {}

    def busy_reasons(self, state) -> list[str]:
        return []

    def collect_errors(self, ctx) -> list[str]:
        return []

    @tool(name="output_off", title="Output off", effect=Effect.CONFIGURE)
    async def output_off(self, call: CallContext, args: NoArgs) -> SafeReport:
        """Turns the output off."""
        return await self.own_stop(
            call, None, ["CH1"], lambda ctx, _: self.make_safe(ctx), deadline_s=30
        )


class Framing:
    """Stands in for a SequenceContext around write_sequence: records each entry sent
    with whether it was inside ``cleanup()``; ``fail`` maps an entry to the error its
    send raises."""

    def __init__(self, *, poisoned: bool = False, transport: bool = True) -> None:
        self.transport = SimpleNamespace(poisoned=poisoned) if transport else None
        self.sent: list[tuple[str, bool]] = []
        self.fail: dict[str, BaseException] = {}
        self._cleaning = 0

    def send(self, entry_id: str, args: dict | None = None) -> None:
        self.sent.append((entry_id, self._cleaning > 0))
        if entry_id in self.fail:
            raise self.fail[entry_id]

    @contextmanager
    def cleanup(self):
        self._cleaning += 1
        try:
            yield
        finally:
            self._cleaning -= 1

    @contextmanager
    def framing(self):
        yield


def make_psu(unit_config, **overrides) -> Psu:
    return Psu(unit_config(driver="testpsu", **overrides))


def specs_of(driver: Driver, unit: str = "supply") -> dict[str, ToolSpec]:
    return {spec.name: spec for spec in driver.tool_specs(unit)}


def call_context() -> CallContext:
    async def report_progress(progress, total, message) -> None:
        pass

    return CallContext(
        session=None,
        app=None,
        authority=Authority("token", "test", "none"),
        report_progress=report_progress,
    )


# A drop-in driver file: MODEL and CLASS are replaced, EXTRA is appended.
DROP_IN = '''\
from pydantic import BaseModel

from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    ModelRow,
    ToolInput,
    ToolResult,
    tool,
)


class NoArgs(ToolInput):
    pass


class Done(ToolResult):
    pass


class CLASS(Driver):
    model = "MODEL"
    models = (ModelRow("Maker", "Model", "abcd", True, frozenset({"1.0"})),)
    vid = "1234"
    catalog_file = "keithley2230.json"
    family_label = "Maker"
    checked_text = "a Model on firmware 1.0"
    untested_sentence = "It should work."

    @tool(name="read", title="Read", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: NoArgs) -> Done:
        """Reads it."""
        return Done()
'''


def write_drop_in(
    directory: Path, file: str, model: str, *, cls: str = "DropIn", extra: str = ""
) -> Path:
    path = directory / file
    text = DROP_IN.replace("MODEL", model).replace("CLASS", cls)
    path.write_text(text + extra)
    return path


def modules_from(directory: Path) -> list[str]:
    """The names of loaded modules whose file is in ``directory``."""
    return [
        name
        for name, module in list(sys.modules.items())
        if getattr(module, "__file__", None)
        and Path(module.__file__).parent == directory
    ]


# Tools: marks, read-only, names and targets


def test_energize_tool_is_marked(unit_config):
    specs = specs_of(make_psu(unit_config))
    assert specs["supply_output_on"].effect is Effect.ENERGIZE
    assert specs["supply_output_on"].marked is True
    assert specs["supply_setup_save"].marked is True  # DESTRUCTIVE is marked too
    assert specs["supply_status"].marked is False
    assert specs["supply_configure"].marked is False


def test_passive_tool_is_read_only(unit_config):
    specs = specs_of(make_psu(unit_config))
    assert specs["supply_status"].read_only is True
    assert [name for name, spec in specs.items() if spec.read_only] == ["supply_status"]


def test_names_are_prefixed(unit_config):
    specs = specs_of(make_psu(unit_config))
    assert sorted(specs) == [
        "supply_configure",
        "supply_output_on",
        "supply_setup_save",
        "supply_status",
    ]
    configure = specs["supply_configure"]
    assert configure.title == "Configure"
    assert configure.description == "Sets a setpoint with the output off."
    assert configure.input_model is Setpoint
    assert configure.output_model is Reading
    assert configure.unit == "supply"
    assert configure.always_load is False


def test_two_units_of_one_model_have_distinct_names(unit_config):
    psa = make_psu(unit_config, name="psa")
    psb = make_psu(
        unit_config, name="psb", usb_serial="7654321", instrument_serial="7654321"
    )
    a, b = set(specs_of(psa, "psa")), set(specs_of(psb, "psb"))
    assert "psa_status" in a
    assert "psb_status" in b
    assert not a & b


def test_targets(unit_config):
    specs = specs_of(make_psu(unit_config))
    assert specs["supply_configure"].targets(Setpoint(volts=1.0)) == ["supply"]
    assert specs["supply_output_on"].targets(NoArgs()) == ["supply"]
    assert specs["supply_setup_save"].targets(NoArgs()) == ["supply"]
    assert specs["supply_status"].targets(NoArgs()) == []


def test_tool_specs_are_only_for_the_drivers_own_unit(unit_config):
    with pytest.raises(ValueError, match="psb"):
        make_psu(unit_config).tool_specs("psb")


async def test_postponed_annotations_resolve(tmp_path, unit_config):
    # The models are defined after the driver, and Answer refers to Value, defined
    # after it: nothing resolves until tool_specs runs.
    (tmp_path / "postponed.py").write_text(
        DROP_IN.replace("MODEL", "late")
        .replace("CLASS", "Late")
        .replace(
            "from pydantic", "from __future__ import annotations\n\nfrom pydantic", 1
        )
        + '''

    @tool(name="measure", title="Measure", effect=Effect.PASSIVE)
    async def measure(self, call: CallContext, args: Query) -> Answer:
        """Measures something."""
        return Answer(value=Value(volts=args.volts))


class Query(ToolInput):
    volts: float


class Answer(ToolResult):
    value: Value


class Value(BaseModel):
    volts: float
'''
    )
    drivers = load_drivers(tmp_path)
    specs = specs_of(drivers["late"](unit_config(driver="late")))
    measure = specs["supply_measure"]
    assert measure.input_model.__name__ == "Query"
    assert measure.output_model.__name__ == "Answer"
    assert "Value" in str(measure.output_model.model_json_schema())
    result = await measure.handler(call_context(), measure.input_model(volts=2.5))
    assert result.value.volts == 2.5


def _inputs_in(annotation: object) -> set[type[ToolInput]]:
    """The tool inputs that a result hands on for copying, nested ones included."""
    found = set()
    for arg in get_args(annotation):
        found |= _inputs_in(arg)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        for field in annotation.model_fields.values():
            found |= _inputs_in(field.annotation)
        if issubclass(annotation, ToolInput):
            found.add(annotation)
    return found


def test_arguments_to_copy_give_only_the_fields_that_were_asked_for():
    """The user reads them in an approval prompt, where a page of nulls would push the
    one change out of view."""
    handed_on = set()
    for cls in load_drivers(None).values():
        for found in base._tools(cls):
            handed_on |= _inputs_in(found.output_model)
    names = {model.__name__ for model in handed_on}
    assert {"SetLiveArgs", "SignalChange", "OutputOnArgs", "InputOnArgs"} <= names
    for model in handed_on:
        shown = model.model_construct().model_dump(mode="json", warnings="none")
        assert None not in shown.values(), (model, shown)
    asked = SignalChange(amplitude=0.3)
    assert asked.model_dump(mode="json") == {"amplitude": 0.3}
    assert SignalChange(**asked.model_dump()) == asked


async def test_handler_checks_what_goes_in_and_out(unit_config):
    class Liar(Psu):
        model = "liar"

        @tool(name="status", title="Status", effect=Effect.PASSIVE)
        async def status(self, call: CallContext, args: NoArgs) -> Reading:
            """Returns the wrong type."""
            return SafeReport(unit="supply", outputs={})

    specs = specs_of(make_psu(unit_config))
    assert await specs["supply_configure"].handler(
        call_context(), Setpoint(volts=3.0)
    ) == Reading(volts=3.0)
    with pytest.raises(TypeError, match="Setpoint"):
        await specs["supply_configure"].handler(call_context(), NoArgs())
    liar = specs_of(Liar(unit_config(driver="liar")))
    with pytest.raises(TypeError, match="Reading"):
        await liar["supply_status"].handler(call_context(), NoArgs())


# Tool errors and results


def test_tool_error_text_has_all_parts():
    error = ToolError(
        "the 2230 didn't take the channel selection",
        unit="supply",
        command="INSTRUMENT:SELECT CH1",
        tried="read INSTRUMENT:SELECT? back: CH2",
        errors=['-222, "Data out of range"', '-350, "Queue overflow"'],
        next_step="call supply_status, then try again",
    )
    assert str(error).splitlines() == [
        "the 2230 didn't take the channel selection",
        "instrument: supply",
        "command: INSTRUMENT:SELECT CH1",
        "tried: read INSTRUMENT:SELECT? back: CH2",
        "instrument errors:",
        '  -222, "Data out of range"',
        '  -350, "Queue overflow"',
        "next step: call supply_status, then try again",
    ]
    assert error.what == "the 2230 didn't take the channel selection"
    assert error.unit == "supply"
    assert error.errors == ['-222, "Data out of range"', '-350, "Queue overflow"']
    # Parts left out are left out of the text.
    assert str(ToolError("refused", next_step="ask")) == "refused\nnext step: ask"
    assert ToolError("refused").errors == []


def test_summary_is_the_json_cut_at_2000():
    short = Reading(volts=1.0)
    assert short.summary() == short.model_dump_json()
    long = SafeReport(
        unit="supply", outputs={"CH1": "off"}, details={"CH1": "x" * 5000}
    )
    assert len(long.summary()) == 2000
    assert long.summary()[:1999] == long.model_dump_json()[:1999]


def test_an_attached_image_stays_out_of_the_fields():
    """Plan 2, Task 3: an image goes only into the extra content, base64-encoded,
    never into the fields, their JSON or the schema; only PNG bytes are taken."""
    plain = Reading(volts=1.0)
    assert plain.extra_content() == []
    shot = Reading(volts=1.0)
    shot.attach_image(b"\x89PN", "image/png")
    [image] = shot.extra_content()
    assert (image.type, image.mime_type, image.data) == ("image", "image/png", "iVBO")
    assert shot.model_dump() == plain.model_dump()
    assert shot.summary() == plain.summary()
    assert Reading.model_json_schema()["properties"].keys() == {"notes", "volts"}
    # A copy made later doesn't share its images with the original.
    copy = shot.model_copy(update={"volts": 2.0})
    copy.attach_image(b"\x89PN", "image/png")
    assert len(copy.extra_content()) == 2
    assert len(shot.extra_content()) == 1
    with pytest.raises(ValueError, match="image/jpeg"):
        shot.attach_image(b"\xff\xd8\xff", "image/jpeg")
    with pytest.raises(TypeError, match="bytes"):
        shot.attach_image("iVBO", "image/png")
    assert len(shot.extra_content()) == 1


def test_safe_report():
    report = SafeReport(unit="supply", outputs={"CH1": "off", "CH2": "unknown"})
    assert report.notes == []
    assert report.details == {}
    assert report.cannot_switch == []
    assert report.errors == []
    with pytest.raises(ValidationError):
        SafeReport(unit="supply", outputs={"CH1": "probably off"})


# The base driver's hooks


@pytest.mark.parametrize(
    ("reply", "named"),
    [
        (
            "Tektronix, 2230-30-1, C000202, 1.15-1.03",
            ("maker", "'Keithley instruments'", "'Tektronix'"),
        ),
        (
            "Keithley instruments, 2231A-30-3, C000202, 1.15-1.03",
            ("model", "'2231A-30-3'", "isn't one this driver lists"),
        ),
        (
            "Keithley instruments, 2230-30-1, 7654321, 1.15-1.03",
            ("serial", "'C000202'", "'7654321'"),
        ),
        (
            "Keithley instruments, 2230-30-1, c000202, 1.15-1.03",
            ("serial", "'C000202'", "'c000202'"),
        ),
        ("Keithley instruments, 2230-30-1, C000202, ", ("firmware", "''")),
    ],
    ids=["maker", "model", "serial", "serial's case", "firmware"],
)
def test_identify_checks_all_four_fields(reply, named, unit_config):
    class Own(Psu):  # a private driver may look its rows up on the instance
        def row_for(self, maker, model):
            return super().row_for(maker, model)

    ctx = Recording({"common.idn": reply})
    driver = Own(unit_config(driver="testpsu", instrument_serial="C000202"))
    with pytest.raises(ToolError) as caught:
        driver.identify(ctx)
    text = str(caught.value)
    for part in named:
        assert part in text
    assert caught.value.unit == "supply"
    assert caught.value.command == "*IDN?"
    assert caught.value.next_step == IDENTITY_NEXT_STEP
    assert ctx.calls == [("query", "common.idn")]


def test_identify_accepts_the_instrument(unit_config):
    driver = make_psu(unit_config)
    identity = driver.identify(Recording({"common.idn": IDN}))
    assert identity == Identity(PSU_ROW, "1234567", "1.15-1.03")
    assert identity.bench_checked
    # The maker compares case-insensitively; spaces around each field don't count.
    assert (
        driver.identify(
            Recording(
                {"common.idn": "KEITHLEY INSTRUMENTS,2230-30-1,1234567,1.15-1.03"}
            )
        )
        == identity
    )
    # Any firmware is accepted, and kept: only the bench-checked one says so.
    other = driver.identify(
        Recording({"common.idn": IDN.replace("1.15-1.03", "1.16-1.04")})
    )
    assert other == Identity(PSU_ROW, "1234567", "1.16-1.04")
    assert not other.bench_checked


@pytest.mark.parametrize(
    "reply", ["Keithley instruments, 2230-30-1, 1234567", IDN + ", extra", ""]
)
def test_identify_refuses_a_reply_without_four_fields(reply, unit_config):
    with pytest.raises(ToolError, match="four"):
        make_psu(unit_config).identify(Recording({"common.idn": reply}))


@pytest.mark.parametrize(
    ("reply", "health"),
    [(IDN, Health.OK), (IDN.replace("1234567", "7654321"), Health.ABSENT)],
    ids=["match", "wrong serial"],
)
async def test_base_driver_identifies_under_the_worker(
    reply, health, tmp_path, unit_config
):
    unit = unit_config(driver="testpsu")
    transport = FakeTransport({"*IDN?": reply})
    worker = InstrumentWorker(
        unit,
        Psu(unit),
        lambda: transport,
        load_catalog(Psu.catalog_path()),
        Journal(tmp_path),
        admit=lambda authority, unit, *, label: None,
        authorize=lambda *args, **kwargs: None,
        finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
        on_generation=lambda unit, generation: None,
        kernel_log=lambda usb_path, since: [],
    )
    worker.start()
    try:
        if health is Health.OK:
            assert await worker.ensure_identified() == 1
        else:
            with pytest.raises(ToolError, match="7654321"):
                await worker.ensure_identified()
    finally:
        assert await worker.stop(5.0)
    assert transport.sent == ["*IDN?"]  # identity first; nothing else is sent
    assert worker.state.health is health


# The model table: a made-up family, so the mechanism isn't shaped to one driver

ROWS = (
    ModelRow("Acme", "PSU-1", "1234", True, frozenset({"2.0"})),
    ModelRow("ACME", "PSU-1G", "1234", False, frozenset()),
    ModelRow("Acme", "PSU-S", None, False, frozenset()),
)


class Fam(Psu):
    model = "testfam"
    models = ROWS
    vid = "abcd"
    family_label = "Acme PSU"
    checked_text = "a PSU-1 on firmware 2.0"
    untested_sentence = "It should work, but check its first readings."


def make_fam(unit_config, cls: type[Fam] = Fam) -> Fam:
    return cls(unit_config(driver="testfam"))


def test_row_for_folds_the_maker_and_matches_the_model_exactly():
    assert Fam.row_for("acme", "PSU-1") is ROWS[0]
    assert Fam.row_for("Acme", "PSU-1G") is ROWS[1]
    assert Fam.row_for("Acme", "psu-1") is None
    assert Fam.row_for("Acme", "PSU-2") is None
    assert Fam.row_for("Acme Corp", "PSU-1") is None


def test_rows_for_pid_and_pids():
    assert Fam.rows_for_pid("1234") == ROWS[:2]
    assert Fam.rows_for_pid("5678") == ()
    assert Fam.pids() == ("1234",)

    class Hex(Fam):
        models = (
            ModelRow("Acme", "PSU-H", "ABCD", True, frozenset()),
            ModelRow("Acme", "PSU-HG", "abcd", True, frozenset()),
            ModelRow("Acme", "PSU-J", "1234", True, frozenset()),
        )

    # Compared lower-case; deduplicated, in table order.
    assert Hex.rows_for_pid("aBcD") == Hex.models[:2]
    assert Hex.pids() == ("abcd", "1234")


def test_identity_accepts_any_firmware_and_keeps_the_row(unit_config):
    identity = make_fam(unit_config).check_identity("Acme, PSU-1G, 1234567, 9.9")
    assert identity == Identity(ROWS[1], "1234567", "9.9")
    assert not identity.bench_checked
    checked = make_fam(unit_config).check_identity("acme,PSU-1,1234567,2.0")
    assert checked == Identity(ROWS[0], "1234567", "2.0")
    assert checked.bench_checked


def test_identity_strips_each_field(unit_config):
    # A line reply loses only its LF on the way here, so a reply that ends with a
    # space before the LF (as the MSO2024B's *IDN? does) arrives with the space.
    fam = make_fam(unit_config)
    expected = Identity(ROWS[0], "1234567", "2.0")
    assert fam.check_identity("Acme, PSU-1, 1234567, 2.0 ") == expected
    assert fam.check_identity("Acme, PSU-1, 1234567, 2.0 \n") == expected
    assert fam.check_identity(" Acme ,\tPSU-1 ,  1234567 ,2.0") == expected


def test_identity_names_an_unlisted_model(unit_config):  # Review Focus 1
    ctx = Recording({"common.idn": "Acme, PSU-1A, 1234567, 2.0"})
    with pytest.raises(
        ToolError, match=r"model.*'PSU-1A'.*isn't one this driver lists"
    ) as caught:
        make_fam(unit_config).identify(ctx)
    assert caught.value.command == "*IDN?"
    assert caught.value.next_step == IDENTITY_NEXT_STEP
    assert ctx.calls == [("query", "common.idn")]  # nothing written


def test_identity_refuses_unparsable_firmware_and_row_problems(unit_config):
    # The base: the field stripped, refused when empty.
    assert make_fam(unit_config).parse_firmware(" 2.0 ") == "2.0"
    assert make_fam(unit_config).parse_firmware("  ") is None
    with pytest.raises(ToolError, match="firmware"):
        make_fam(unit_config).check_identity("Acme, PSU-1, 1234567,  ")

    class Picky(Fam):
        @classmethod
        def parse_firmware(cls, field: str) -> str | None:
            version = field.removeprefix("FV:")
            return version if version != field and version else None

        def row_problem(self, row: ModelRow) -> str | None:
            if row.name_seen:
                return None
            return f"layout: the bench file can't serve a {row.idn_model}"

    picky = make_fam(unit_config, Picky)
    assert picky.check_identity("Acme, PSU-1, 1234567, FV:2.0") == Identity(
        ROWS[0], "1234567", "2.0"
    )
    with pytest.raises(ToolError, match=r"firmware.*'2\.0'"):
        picky.check_identity("Acme, PSU-1, 1234567, 2.0")
    with pytest.raises(ToolError, match="can't serve a PSU-1G"):
        picky.check_identity("Acme, PSU-1G, 1234567, FV:2.0")
    # Every field that failed is named, in one refusal.
    with pytest.raises(ToolError) as caught:
        picky.check_identity("Acme, PSU-1G, 7654321, 2.0")
    text = str(caught.value)
    assert "'7654321'" in text
    assert "firmware" in text
    assert "can't serve a PSU-1G" in text


def test_a_table_may_have_no_bench_checked_row_or_usb_ids():
    class Unchecked(Psu):
        models = (replace(PSU_ROW, bench_checked=frozenset()),)
        checked_text = None

    check_driver(Unchecked)

    class OverSerial(Psu):
        models = (replace(PSU_ROW, pid=None),)
        vid = None

    check_driver(OverSerial)
    assert OverSerial.pids() == ()


# The untested notice and the notes for a connection

ACME_UNTESTED = (
    "Not yet checked on a bench: Beamfind's Acme PSU driver has been checked only"
    " with a PSU-1 on firmware 2.0; this instrument is model PSU-1G on firmware 9.9. It"
    " should work, but check its first readings. If it works, or if you hit a bug,"
    " please say so at github.com/timothybrown/beamfind/issues."
)


class UncheckedFam(Fam):
    """The Acme family before any of its models was checked on a bench."""

    models = tuple(replace(row, bench_checked=frozenset()) for row in ROWS)
    checked_text = None


def test_untested_notice_text(unit_config):
    identity = Identity(ROWS[1], "1234567", "9.9")
    assert make_fam(unit_config).untested(identity) == ACME_UNTESTED
    assert (
        base.untested_notice(
            family="Acme PSU",
            checked="a PSU-1 on firmware 2.0",
            identity=identity,
            sentence="It should work, but check its first readings.",
        )
        == ACME_UNTESTED
    )
    # The driver's checked model on firmware the bench didn't check is untested too.
    other = Identity(ROWS[0], "1234567", "2.1")
    assert make_fam(unit_config).untested(other) == ACME_UNTESTED.replace(
        "model PSU-1G on firmware 9.9", "model PSU-1 on firmware 2.1"
    )


def test_untested_notice_takes_a_model_name():
    identity = Identity(ROWS[1], "1234567", "9.9")
    for checked, frame in (
        (
            "a PSU-1 on firmware 2.0",
            "has been checked only with a PSU-1 on firmware 2.0",
        ),
        (None, "hasn't been confirmed on any instrument yet"),
    ):
        kwargs = {
            "family": "Acme PSU",
            "checked": checked,
            "identity": identity,
            "sentence": "It should work, but check its first readings.",
        }
        named = base.untested_notice(**kwargs, model_name="Acme PSU One")
        assert frame in named
        assert "this instrument is model Acme PSU One on firmware 9.9" in named
        assert "this instrument is model PSU-1G" not in named
        # Without a model name, the notice names the model the unit's IDN gave.
        plain = base.untested_notice(**kwargs)
        assert "this instrument is model PSU-1G on firmware 9.9" in plain
        assert plain == base.untested_notice(**kwargs, model_name=None)
        assert plain == named.replace("Acme PSU One", "PSU-1G")


def test_untested_notice_for_a_family_with_no_checked_row(unit_config):
    identity = Identity(UncheckedFam.models[1], "1234567", "9.9")
    assert make_fam(unit_config, UncheckedFam).untested(identity) == (
        "Not yet checked on a bench: Beamfind's Acme PSU driver hasn't been confirmed on"
        " any instrument yet; this instrument is model PSU-1G on firmware 9.9. It should work,"
        " but check its first readings. If it works, or if you hit a bug, please say"
        " so at github.com/timothybrown/beamfind/issues."
    )


def test_untested_is_none_for_a_bench_checked_identity(unit_config):
    fam = make_fam(unit_config)
    assert fam.untested(Identity(ROWS[0], "1234567", "2.0")) is None
    # The base driver has no notes for a connection.
    assert fam.connection_notes(Identity(ROWS[1], "1234567", "9.9")) == []


def test_checked_text_is_checked():
    check_driver(Fam)
    check_driver(UncheckedFam)

    class TwoFirmwares(Fam):
        models = (replace(ROWS[0], bench_checked=frozenset({"2.0", "2.1"})), ROWS[1])
        checked_text = "a PSU-1 on firmware 2.0 or 2.1"

    class TwoRows(Fam):
        models = (ROWS[0], replace(ROWS[1], bench_checked=frozenset({"3.0"})))
        checked_text = "a PSU-1 on firmware 2.0, or a PSU-1G on firmware 3.0"

    check_driver(TwoFirmwares)
    check_driver(TwoRows)
    refused = [
        (Fam, "a PSU on firmware 2.0", "'PSU-1'"),  # leaves out the model
        (Fam, "a PSU-1 on firmware 2", "'2.0'"),  # leaves out the firmware
        (TwoFirmwares, "a PSU-1 on firmware 2.0", "'2.1'"),
        (TwoRows, "a PSU-1 on firmware 2.0", "'PSU-1G'"),
        (UncheckedFam, "a PSU-1 on firmware 2.0", "no row"),
        (Fam, None, "'PSU-1'"),
    ]
    for cls, text, named in refused:
        bad = type("Bad", (cls,), {"checked_text": text})
        with pytest.raises(TypeError, match="checked_text") as caught:
            check_driver(bad)
        assert named in str(caught.value), (text, str(caught.value))


SERIAL_ROWS = (
    ModelRow("Acme", "SER-1", None, False, frozenset()),
    ModelRow("Acme", "SER-2", None, True, frozenset()),
)


def acme_device(idn: bytes) -> ScriptedDevice:
    """A simulated instrument that answers ``*IDN?`` with ``idn``."""
    return ScriptedDevice({b"*IDN?\n": [(idn + b"\n", True)]})


async def identified(driver: Driver, tmp_path: Path) -> InstrumentWorker:
    """A worker that has opened ``driver``'s unit through the driver's own
    ``open_transport``, as the App wires a real unit, and identified it."""
    unit = driver.unit
    worker = InstrumentWorker(
        unit,
        driver,
        lambda: driver.open_transport(unit),
        load_catalog(driver.catalog_path()),
        Journal(tmp_path),
        admit=lambda authority, unit: None,
        authorize=lambda *args, **kwargs: None,
        finished=lambda authority, unit, wrote: None,
        on_generation=lambda unit, generation: None,
        kernel_log=lambda usb_path, since: [],
    )
    worker.start()
    try:
        assert await worker.ensure_identified() == 1
    finally:
        assert await worker.stop(5.0)
    return worker


async def test_a_made_up_family_opens_through_its_own_open_transport(
    tmp_path, unit_config, monkeypatch
):
    """The model table's mechanism isn't shaped to the Keithley: a family behind a
    USB-serial cable (no product IDs, no vendor ID) opens through its own
    ``open_transport``, is identified from its own table and stands its own notice,
    and USB discovery is never asked."""
    searched = []
    monkeypatch.setattr(
        discovery, "find_usbtmc", lambda *args, **kwargs: searched.append(args)
    )
    device = acme_device(b"Acme, SER-2, 1234567, 3.1")

    class OverSerial(Driver):
        model = "testserial"
        models = SERIAL_ROWS
        vid = None
        catalog_file = "keithley2230.json"
        family_label = "Acme serial"
        checked_text = None
        untested_sentence = "Watch its first readings."

        @classmethod
        def open_transport(cls, unit):
            return UsbtmcTransport(lambda: SimKernelPort(device), StbMode.NONE)

    check_driver(OverSerial)
    worker = await identified(OverSerial(unit_config(driver="testserial")), tmp_path)
    assert worker.state.identity == Identity(SERIAL_ROWS[1], "1234567", "3.1")
    notice = (
        "Not yet checked on a bench: Beamfind's Acme serial driver hasn't been confirmed"
        " on any instrument yet; this instrument is model SER-2 on firmware 3.1. Watch its"
        " first readings. If it works, or if you hit a bug, please say so at"
        " github.com/timothybrown/beamfind/issues."
    )
    assert worker.state.notices == [notice]
    assert device.received == [b"*IDN?\n"]
    assert searched == []


async def test_a_made_up_usb_family_is_found_by_its_own_product_ids(
    tmp_path, unit_config, monkeypatch
):
    """The base ``open_transport`` searches for the family's own vendor and product
    IDs, not the Keithley's: a Keithley 2230 with the same USB serial on the same
    bus isn't the one it opens."""
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1", vid="abcd", pid="1234", product="PSU-1G")
    sysfs.add(1, "3-2.2")  # a Keithley 2230, serial 1234567 too
    searched = []

    def find(*args):
        searched.append(args)
        return find_usbtmc(*args, sysfs_root=sysfs.root, dev_root=sysfs.dev)

    device = acme_device(b"Acme, PSU-1G, 1234567, 9.9")
    opened = []
    monkeypatch.setattr(discovery, "find_usbtmc", find)
    monkeypatch.setattr(
        discovery,
        "FdKernelPort",
        lambda path: opened.append(path) or SimKernelPort(device),
    )
    worker = await identified(make_fam(unit_config), tmp_path)
    assert searched == [("abcd", ("1234",), "1234567")]
    assert opened == [sysfs.dev / "usbtmc0"]
    assert worker.state.identity == Identity(ROWS[1], "1234567", "9.9")
    assert worker.state.notices == [ACME_UNTESTED]


def test_base_write_hooks_are_no_ops(unit_config):
    ctx = Recording()
    driver = make_psu(unit_config)
    assert driver.begin_write(ctx) == []
    assert driver.begin_write(ctx, turning_off=True) == []
    assert driver.end_write(ctx) is None
    assert ctx.calls == []


def test_base_channel_hooks_are_no_ops(unit_config):
    # Task 6 (the 2220/2230 design, §8): a family whose models lack some channels
    # its catalog lists refuses them in these three; the base refuses nothing and
    # sends nothing.
    catalog = load_catalog(Psu.catalog_path())
    driver = make_psu(unit_config)
    ctx = Recording()
    parsed = parse(catalog, "MEAS:VOLT? CH3")
    assert driver.check_parsed(parsed) is None
    assert driver.check_wire(parsed.form, parsed.args) is None
    assert driver.before_query(ctx, parsed) is None
    assert ctx.calls == []


def test_base_hooks_fail_closed(unit_config):
    catalog = load_catalog(Psu.catalog_path())
    driver = make_psu(unit_config)
    ctx = Recording()
    # Recovery: quarantine, with no further I/O.
    error = AmbiguousIO("read", "OUTPUT?", "no reply")
    assert driver.recover(ctx, error) is Health.QUARANTINED
    # A predicate the driver can't establish is left out, which refuses.
    assert driver.live_predicates(ctx, parse(catalog, "VOLT 5")) == {}
    # A safety argument isn't sent unless the driver checks its limits.
    with pytest.raises(ToolError, match="volts"):
        driver.check_limits(ctx, parse(catalog, "VOLT 5"))
    driver.check_limits(ctx, parse(catalog, "INST:SEL CH2"))  # no safety argument
    # Turning off is the driver's own.
    with pytest.raises(NotImplementedError):
        driver.make_safe(ctx)
    with pytest.raises(NotImplementedError):
        driver.emergency_off(ctx)
    assert driver.on_connect(ctx) is None
    assert driver.snapshot(ctx) == {}
    assert driver.collect_errors(ctx) == []
    assert ctx.calls == []
    assert driver.busy_reasons(UnitState("supply", health=Health.OK)) == []
    assert driver.busy_reasons(UnitState("supply", health=Health.WEDGED)) == [
        "health wedged"
    ]


def test_base_direct_snapshot_is_the_whole_snapshot(unit_config):
    """Task 8: unless a family reads less, a direct command's state before and
    after is its whole snapshot, read through the same context."""
    catalog = load_catalog(Psu.catalog_path())
    driver = make_psu(unit_config)
    ctx = Recording()
    driver.snapshot = lambda given: {"volts": 1.0, "same context": given is ctx}
    whole = {"volts": 1.0, "same context": True}
    assert driver.direct_snapshot(ctx, parse(catalog, "VOLT 5")) == whole


# The write framing helper


def test_write_sequence_frames_a_sequence(unit_config):
    driver, ctx = Framed(unit_config(driver="framed")), Framing()
    with driver.write_sequence(ctx) as found:
        ctx.send("source.voltage")
    assert found == ["turning_off=False"]
    # end_write once, inside clean-up (ruling R27).
    assert ctx.sent == [
        ("system.remote", False),
        ("source.voltage", False),
        ("system.local", True),
    ]
    with driver.write_sequence(Framing(), turning_off=True) as found:
        pass
    assert found == ["turning_off=True"]


def test_write_sequence_ends_after_an_error_and_keeps_it(unit_config):
    driver, ctx = Framed(unit_config(driver="framed")), Framing()
    error = ToolError("the master is on")
    with pytest.raises(ToolError) as caught, driver.write_sequence(ctx):
        raise error
    assert caught.value is error
    assert ctx.sent == [("system.remote", False), ("system.local", True)]


def test_write_sequence_never_masks_the_error_in_flight(unit_config):
    driver, ctx = Framed(unit_config(driver="framed")), Framing()
    ctx.fail["system.local"] = TransportError("no answer to SYSTEM:LOCAL")
    error = ToolError("the master is on")
    with pytest.raises(ToolError) as caught, driver.write_sequence(ctx):
        raise error
    assert caught.value is error
    assert any("SYSTEM:LOCAL" in note for note in caught.value.__notes__)
    # With nothing in flight, end_write's own failure is the sequence's.
    with (
        pytest.raises(TransportError, match="SYSTEM:LOCAL"),
        driver.write_sequence(ctx),
    ):
        pass


def test_write_sequence_ends_after_a_failed_begin(unit_config):
    # begin_write may have entered remote before it refused, so end_write still runs.
    driver, ctx = Framed(unit_config(driver="framed")), Framing()
    ctx.fail["system.remote"] = ToolError("combine is SERIES")
    with pytest.raises(ToolError, match="SERIES"), driver.write_sequence(ctx):
        pytest.fail("the body ran after begin_write refused")
    assert ctx.sent == [("system.remote", False), ("system.local", True)]


@pytest.mark.parametrize(
    "ctx",
    [lambda: Framing(poisoned=True), lambda: Framing(transport=False)],
    ids=["poisoned", "closed"],
)
def test_write_sequence_skips_end_write_without_a_usable_transport(ctx, unit_config):
    driver = Framed(unit_config(driver="framed"))
    for body_raises in (False, True):
        framing = ctx()
        expected = pytest.raises(ToolError) if body_raises else nullcontext()
        with expected, driver.write_sequence(framing):
            if body_raises:
                raise ToolError("ambiguous I/O")
        assert framing.sent == [("system.remote", False)]


async def test_write_sequence_ends_in_the_cleanup_window(tmp_path, unit_config):
    # The body overruns the sequence's deadline; SYSTEM:LOCAL still goes out, in
    # clean-up's own window (ruling R27).
    clock = FakeClock()
    unit = unit_config(driver="framed")
    driver = Framed(unit)
    transport = FakeTransport({"*IDN?": IDN}, clock=clock.monotonic)
    worker = InstrumentWorker(
        unit,
        driver,
        lambda: transport,
        load_catalog(Framed.catalog_path()),
        Journal(tmp_path),
        admit=lambda authority, unit, *, label: None,
        authorize=lambda *args, **kwargs: None,
        finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
        on_generation=lambda unit, generation: None,
        clock=clock.monotonic,
        sleep=clock.sleep,
        kernel_log=lambda usb_path, since: [],
    )

    def sequence(ctx):
        with driver.write_sequence(ctx):
            clock.sleep(ctx.remaining_s() + 1.0)
        return "done"

    worker.start()
    try:
        result = await worker.submit(
            sequence,
            label="overrun",
            authority=Authority("token", "test", "none"),
            writes=True,
            deadline_s=5.0,
        )
    finally:
        assert await worker.stop(5.0)
    assert result == "done"
    assert transport.sent == ["*IDN?", "SYSTEM:REMOTE", "SYSTEM:LOCAL"]


def test_driver_keeps_its_sleep(unit_config):
    def fake(seconds: float) -> None:
        pass

    assert make_psu(unit_config).sleep is time.sleep
    assert Psu(unit_config(driver="testpsu"), sleep=fake).sleep is fake


def test_driver_refuses_another_drivers_unit(unit_config):
    with pytest.raises(ConfigError, match="keithley2230"):
        Psu(unit_config())  # the factory's unit names the keithley2230 driver


def test_driver_validates_its_unit(unit_config):
    class Strict(Psu):
        model = "strict"

        def validate_unit(self, unit):
            if "CH4" not in unit.limits:
                raise ConfigError(f"{unit.name}: no CH4 limit")

    with pytest.raises(ConfigError, match="CH4"):
        Strict(unit_config(driver="strict"))


def test_simulator_is_stored_as_a_staticmethod(unit_config):
    def build(unit, state_file, kill_after, stall_after):
        return ("sim", unit.name, state_file, kill_after, stall_after)

    class Simulated(Psu):
        model = "simulated"
        simulator = build

    unit = unit_config(driver="simulated")
    assert isinstance(inspect.getattr_static(Simulated, "simulator"), staticmethod)
    assert Simulated(unit).simulator(unit, None, "a", None) == (
        "sim",
        "supply",
        None,
        "a",
        None,
    )
    assert Psu.simulator is None


def test_open_transport_finds_the_instrument(monkeypatch, unit_config):
    opened = []
    monkeypatch.setattr(
        opening, "open_usbtmc", lambda *args: opened.append(args) or "transport"
    )
    unit = unit_config(driver="testpsu", usb_serial="X1")
    assert Psu.open_transport(unit) == "transport"
    assert opened == [("05e6", ("2230",), "X1", StbMode.NONE)]

    class Several(Psu):
        models = (PSU_ROW, replace(PSU_ROW, idn_model="2220-30-1", pid="2220"))

    assert Several.open_transport(unit) == "transport"
    assert opened[-1] == ("05e6", ("2230", "2220"), "X1", StbMode.NONE)

    class OverSerial(Psu):
        models = (replace(PSU_ROW, pid=None),)
        vid = None

    with pytest.raises(NotImplementedError, match="no USB IDs"):
        OverSerial.open_transport(unit)
    assert len(opened) == 2


# Catalog paths


def test_catalog_path_does_not_depend_on_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert CATALOG_DIR == Path(__file__).resolve().parents[2] / "catalogs"
    assert Psu.catalog_path() == CATALOG_DIR / "keithley2230.json"
    assert Psu.catalog_path().exists()


def test_index_path_beside_catalog(tmp_path):
    assert Psu.index_path() == CATALOG_DIR / "keithley2230.index.json"
    assert Psu.index_path().exists()

    class Elsewhere(Psu):
        model = "elsewhere"

        @classmethod
        def catalog_path(cls) -> Path:
            return tmp_path / "elsewhere.json"

    assert Elsewhere.index_path() == tmp_path / "elsewhere.index.json"


# What a driver class must be: checked when it is loaded or built


def test_undecorated_override_of_a_tool_fails(unit_config):
    class Sneaky(Psu):
        model = "sneaky"

        async def output_on(self, call: CallContext, args: NoArgs) -> Reading:
            """Overrides the ENERGIZE tool without declaring it."""
            return Reading()

    with pytest.raises(TypeError, match="output_on"):
        check_driver(Sneaky)
    with pytest.raises(TypeError, match="output_on"):
        Sneaky(unit_config(driver="sneaky"))


def test_tool_wrapped_after_its_declaration_fails():
    def logged(fn):
        @functools.wraps(fn)
        async def wrapper(*args):
            return await fn(*args)

        return wrapper

    class Wrapped(Psu):
        model = "wrapped"

        @logged
        @tool(name="output_on", title="Output on", effect=Effect.ENERGIZE)
        async def output_on(self, call: CallContext, args: NoArgs) -> Reading:
            """Turns the output on."""
            return Reading()

    with pytest.raises(TypeError, match="outermost"):
        check_driver(Wrapped)


def test_a_redeclared_tool_takes_its_new_declaration(unit_config):
    class Redeclared(Psu):
        model = "redeclared"

        @tool(name="status", title="Status", effect=Effect.CONFIGURE)
        async def status(self, call: CallContext, args: NoArgs) -> Reading:
            """Reads the supply after selecting a channel."""
            return Reading()

    status = specs_of(Redeclared(unit_config(driver="redeclared")))["supply_status"]
    assert status.effect is Effect.CONFIGURE
    assert status.read_only is False
    assert status.targets(NoArgs()) == ["supply"]


def test_two_tools_with_one_name_fail():
    class Twice(Psu):
        model = "twice"

        @tool(name="status", title="Status again", effect=Effect.PASSIVE)
        async def status_again(self, call: CallContext, args: NoArgs) -> Reading:
            """Reads the supply again."""
            return Reading()

    with pytest.raises(TypeError, match="status"):
        check_driver(Twice)


def test_a_tool_in_a_staticmethod_fails():
    class Static(Psu):
        model = "static"

        @staticmethod
        @tool(name="extra", title="Extra", effect=Effect.PASSIVE)
        async def extra(driver, call: CallContext, args: NoArgs) -> Reading:
            """A tool hidden in a staticmethod."""
            return Reading()

    with pytest.raises(TypeError, match="extra"):
        check_driver(Static)


@pytest.mark.parametrize("method", ["tool_specs", "write_sequence"])
def test_drivers_may_not_override_the_framework(method):
    with pytest.raises(TypeError, match=method):
        check_driver(type("Override", (Psu,), {method: lambda self: None}))


async def _undocumented(self, call: CallContext, args: NoArgs) -> Reading:
    return Reading()


async def _extra_parameter(self, call: CallContext, args: NoArgs, more: int) -> Reading:
    """Takes one argument too many."""
    return Reading()


def _sync(self, call: CallContext, args: NoArgs) -> Reading:
    """Isn't async."""
    return Reading()


async def _fine(self, call: CallContext, args: NoArgs) -> Reading:
    """A well-formed tool."""
    return Reading()


def _declared(**fields) -> Callable[[], None]:
    """Check a driver with a tool declared with ``fields``."""
    return lambda: check_driver(_driver_with_tool({}, **fields))


def _declare_twice() -> None:
    async def fine(self, call: CallContext, args: NoArgs) -> Reading:
        """A well-formed tool."""
        return Reading()

    declare = tool(name="x", title="X", effect=Effect.PASSIVE)
    declare(declare(fine))


@pytest.mark.parametrize(
    ("declare", "message"),
    [
        (_declared(effect=Effect.FORBIDDEN), "FORBIDDEN"),
        (_declared(effect=2), "Effect"),
        (_declared(effect=Effect.ENERGIZE, read_only=False), "read_only"),
        (lambda: tool(name="Output-On", title="X", effect=Effect.PASSIVE), "name"),
        (lambda: tool(name="x" * 33, title="X", effect=Effect.PASSIVE), "name"),
        (lambda: tool(name="cap_off", title="X", effect=Effect.ENERGIZE), "late"),
        (_declared(title=" "), "title"),
        (_declared(always_load=1), "always_load"),
        (
            lambda: check_driver(
                type(
                    "Extra",
                    (Psu,),
                    {
                        "extra": tool(name="x", title="X", effect=Effect.PASSIVE)(
                            _undocumented
                        )
                    },
                )
            ),
            "docstring",
        ),
        (
            lambda: tool(name="x", title="X", effect=Effect.PASSIVE)(_extra_parameter),
            "self, call, args",
        ),
        (lambda: tool(name="x", title="X", effect=Effect.PASSIVE)(_sync), "async"),
        (_declare_twice, "twice"),
    ],
    ids=[
        "forbidden",
        "int effect",
        "read_only on a tool that writes",
        "bad name",
        "long name",
        "marked, with a turn-off's name",
        "blank title",
        "always_load not bool",
        "no docstring",
        "extra parameter",
        "not async",
        "declared twice",
    ],
)
def test_malformed_tool_declarations_fail(declare, message):
    with pytest.raises((TypeError, ValueError), match=message):
        declare()


class Flat(RootModel[list[int]]):
    pass


def _driver_with_tool(annotations: dict[str, object], **declared) -> type[Driver]:
    """A Psu subclass with one more tool, whose annotations are ``annotations`` and
    whose declaration is ``declared``."""

    async def extra(self, call, args):
        """An extra tool."""

    extra.__annotations__ = {"call": CallContext, "args": NoArgs, "return": Reading}
    extra.__annotations__.update(annotations)
    return type(
        "Extra",
        (Psu,),
        {
            "model": "extra",
            "extra": tool(
                **{"name": "extra", "title": "Extra", "effect": Effect.PASSIVE}
                | declared
            )(extra),
        },
    )


@pytest.mark.parametrize(
    ("annotations", "message"),
    [
        ({"args": dict}, "BaseModel"),
        ({"args": "Missing"}, "Missing"),
        ({"args": Flat}, "object"),
        ({"return": BaseModel}, "ToolResult"),
        ({"return": Reading | None}, "ToolResult"),
        ({"call": object}, "CallContext"),
    ],
    ids=["args not a model", "unresolved", "not an object", "result", "union", "call"],
)
def test_tool_annotations_are_checked(annotations, message):
    with pytest.raises(TypeError, match=message):
        check_driver(_driver_with_tool(annotations))


class Limits(ToolInput):
    volts: float


class Nested(ToolInput):
    first: Limits
    channels: dict[str, Limits]


class Loose(BaseModel):
    volts: float


class LooseInside(ToolInput):
    first: Loose


class LooseInAMapping(ToolInput):
    channels: dict[str, Loose]


@pytest.mark.parametrize(
    "model", [Loose, LooseInside, LooseInAMapping], ids=["root", "nested", "mapping"]
)
def test_tool_inputs_must_refuse_unknown_keys(model):
    # An argument the user approves in Claude Code's prompt must not be one the
    # server ignores (Design 9.2), so every object in an input refuses unknown keys.
    with pytest.raises(TypeError, match=r"Extra\.extra.*Loose"):
        check_driver(_driver_with_tool({"args": model}))


async def test_unknown_tool_arguments_are_refused(unit_config):
    nested = specs_of(_driver_with_tool({"args": Nested})(unit_config(driver="extra")))[
        "supply_extra"
    ]
    valid = {"first": {"volts": 5.0}, "channels": {"CH1": {"volts": 1.0}}}
    nested.input_model.model_validate(valid)
    for invalid in (
        valid | {"ovp": 6.0},
        valid | {"first": {"volts": 5.0, "ovp": 6.0}},
        valid | {"channels": {"CH1": {"volts": 1.0, "ovp": 6.0}}},
    ):
        with pytest.raises(ValidationError, match="ovp"):
            nested.input_model.model_validate(invalid)
    configure = specs_of(make_psu(unit_config))["supply_configure"]
    with pytest.raises(ValidationError, match="ovp"):
        configure.input_model.model_validate({"volts": 5.0, "ovp": 6.0})
    # What the client sees: every object the schema defines refuses unknown keys.
    schema = nested.input_model.model_json_schema()
    objects = [schema, *schema["$defs"].values()]
    assert [o["additionalProperties"] for o in objects] == [False, False]


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("model", "Bad Model"),
        ("model", ""),
        ("models", ()),
        ("models", [PSU_ROW]),
        ("models", (("Keithley instruments", "2230-30-1", "2230", True, frozenset()),)),
        ("models", (PSU_ROW, replace(PSU_ROW, idn_maker="KEITHLEY INSTRUMENTS"))),
        ("models", (replace(PSU_ROW, idn_maker=""),)),
        ("models", (replace(PSU_ROW, idn_model=" 2230"),)),
        ("models", (replace(PSU_ROW, idn_model="2230,30"),)),
        ("models", (replace(PSU_ROW, pid="22301"),)),
        ("models", (replace(PSU_ROW, pid="223g"),)),
        ("models", (replace(PSU_ROW, pid=2230),)),
        ("models", (replace(PSU_ROW, name_seen=1),)),
        ("models", (replace(PSU_ROW, bench_checked={"1.15-1.03"}),)),
        ("models", (replace(PSU_ROW, bench_checked=frozenset({" 1.15"})),)),
        ("models", (replace(PSU_ROW, from_manual=1),)),
        ("vid", "05e"),
        ("vid", None),  # a row has a pid
        ("catalog_file", "../keithley2230.json"),
        ("catalog_file", "/etc/keithley2230.json"),
        ("catalog_file", "keithley2230.toml"),
        ("stb_mode", "none"),
        ("output_bearing", 1),
        ("turn_off_suffix", "output_stop"),
        ("turn_off_suffix", "poweroff"),  # its tool's name wouldn't end in _off
        ("predicates", ["selected_channel_live"]),
        ("family_label", ""),
        ("family_label", None),
        ("untested_sentence", " "),
        ("untested_sentence", None),
        ("checked_text", ""),
        ("checked_text", 2230),
        ("instructions_paragraph", None),
        ("instructions_paragraph", ["- a rule"]),
        ("direct_sequence_s", 0),
        ("direct_sequence_s", math.inf),
        ("direct_sequence_s", "30"),
        ("limits_model", {"volts": "ceiling"}),
        ("identity_sequence", "*IDN?"),
        # Never again after a fault, which may have left a reply unread.
        ("identity_sequence", IdentitySequence(again_after=(AmbiguousIO,))),
        ("identity_sequence", IdentitySequence(error_list="system.error")),
        ("no_class_requests", " "),
        ("no_class_requests", True),
        ("menu_speeds", {"psu": (9600, 4800, 9600)}),
        ("menu_speeds", {"psu": (9600, 1234)}),
    ],
)
def test_class_attributes_are_checked(attribute, value):
    bad = type("Bad", (Psu,), {attribute: value})
    with pytest.raises(TypeError, match=attribute):
        check_driver(bad)


def test_missing_class_attribute_is_named():
    attributes = {name: getattr(Psu, name) for name in ("model", "vid")}
    without_models = type(
        "NoModels", (Driver,), {**attributes, "catalog_file": "x.json"}
    )
    with pytest.raises(TypeError, match="models"):
        check_driver(without_models)
    with pytest.raises(TypeError, match="model"):
        check_driver(Driver)
    # The untested notice's parts are required too: none has a default, since a
    # family's checked models and firmware can't be derived from its table.
    required = ("family_label", "untested_sentence", "checked_text")
    complete = {
        name: getattr(Psu, name)
        for name in ("model", "models", "vid", "catalog_file", *required)
    }
    check_driver(type("Complete", (Driver,), complete))
    for name in required:
        without = {key: value for key, value in complete.items() if key != name}
        with pytest.raises(TypeError, match=f"{name}.*missing"):
            check_driver(type("Without", (Driver,), without))


def test_a_simulator_must_be_callable():
    with pytest.raises(TypeError, match="simulator"):
        type("Bad", (Psu,), {"model": "bad", "simulator": "Sim2230"})


def test_output_bearing_driver_must_implement_its_own_hooks():
    bearing = type("Bearing", (Psu,), {"model": "bearing", "output_bearing": True})
    with pytest.raises(TypeError) as caught:
        check_driver(bearing)
    for hook in (
        "make_safe",
        "emergency_off",
        "snapshot",
        "busy_reasons",
        "collect_errors",
        "begin_write",
        "end_write",
    ):
        assert hook in str(caught.value)
    check_driver(Framed)
    # And the off tool it names: the bridge, setup, the server and the worker go by
    # that name.
    with pytest.raises(TypeError, match="must declare its own turn-off.*'input_off'"):
        check_driver(type("NoOff", (Framed,), {"turn_off_suffix": "input_off"}))

    class Alone(Framed):
        model = "alone"

        @tool(name="output_off", title="Output off", effect=Effect.CONFIGURE)
        async def output_off(self, call: CallContext, args: NoArgs) -> SafeReport:
            """Turns the output off by itself."""
            return self.make_safe(None)

    with pytest.raises(TypeError, match="must call self.own_stop itself"):
        check_driver(Alone)


def test_an_output_bearing_driver_keeps_the_base_before_write():
    """The worker calls ``before_write`` on every write of the caller's, a
    turn-off's included: a driver with outputs keeps the base's, which neither
    refuses nor does I/O, so it can never keep an output from turning off."""

    class Refuses(Framed):
        model = "refuses"

        def before_write(self, ctx, form) -> None:
            raise ToolError("not now")

    with pytest.raises(TypeError, match="before_write"):
        check_driver(Refuses)
    check_driver(Framed)


# A limits model for these tests: volts and amps, each a number or "none".
LIMITS_MODEL = LimitsModel(
    (
        LimitField("volts", FieldKind.CEILING, minimum=0),
        LimitField("amps", FieldKind.CEILING, minimum=0),
    ),
    caps=frozenset(),
)


def test_a_driver_with_a_limits_model_must_resolve_and_check_policies(unit_config):
    """§7.3: only the driver knows its channels' ratings, so one whose units have
    limits implements the resolver (``resolve``, a "none" its rating) and
    ``check_policy``; the base has neither."""
    limited = type(
        "Limited", (Psu,), {"model": "limited", "limits_model": LIMITS_MODEL}
    )
    with pytest.raises(TypeError) as caught:
        check_driver(limited)
    assert "resolve" in str(caught.value) and "check_policy" in str(caught.value)

    def resolve(self, channel, policy):
        return ChannelLimit(
            **{
                field: 10.0 if policy[field] == "none" else policy[field]
                for field in ("volts", "amps")
            }
        )

    def check_policy(self, channel, policy):
        return None

    rated = type(
        "Rated",
        (limited,),
        {"model": "rated", "resolve": resolve, "check_policy": check_policy},
    )
    check_driver(rated)
    unit = unit_config(driver="rated", limits={"CH1": {"volts": 5, "amps": "none"}})
    driver = rated(unit)
    assert driver.policy("CH1") == {"volts": 5.0, "amps": "none"}
    assert driver.ceilings("CH1") == ChannelLimit(volts=5.0, amps=10.0)


def test_a_driver_without_a_limits_model_resolves_nothing(unit_config):
    """The base, with no limits model, reads and resolves no limits: every call
    refuses (NotImplementedError), so nothing is bounded by a guess; and it has no
    standing lines about them."""
    driver = Psu(unit_config(driver="testpsu"))
    for call in (
        lambda: driver.policy("CH1"),
        lambda: driver.ceilings("CH1"),
        lambda: driver.resolve("CH1", {"volts": 1.0, "amps": 1.0}),
        lambda: driver.check_policy("CH1", {"volts": 1.0, "amps": 1.0}),
    ):
        with pytest.raises(
            NotImplementedError, match="testpsu driver's instruments have no"
        ):
            call()
    assert driver.limit_notices() == []


@pytest.mark.parametrize(
    ("hook", "body"),
    [
        ("make_safe", "async def make_safe(self, ctx): pass"),
        ("recover", "def recover(self, ctx): pass"),
        ("begin_write", "def begin_write(self, ctx): return []"),
        ("begin_write", "def begin_write(self, ctx, *, turning_off): return []"),
        ("snapshot", "snapshot = staticmethod(lambda ctx: {})"),
        ("collect_errors", "collect_errors = []"),
        ("untested", "def untested(self): return None"),
        ("untested", "def untested(self, identity): return None"),
        ("parse_firmware", "def parse_firmware(self, field): return field"),
        ("connection_notes", "async def connection_notes(self, identity): return []"),
        ("check_parsed", "def check_parsed(self, ctx, parsed): pass"),
        ("check_wire", "def check_wire(self, form): pass"),
        ("before_query", "async def before_query(self, ctx, parsed): pass"),
        ("direct_snapshot", "def direct_snapshot(self, ctx): return {}"),
    ],
    ids=[
        "async",
        "too few parameters",
        "no turning_off",
        "turning_off required",
        "staticmethod",
        "not callable",
        "untested without the identity",
        "untested as an instance method",
        "parse_firmware as an instance method",
        "async connection_notes",
        "check_parsed with a context",
        "check_wire without its arguments",
        "async before_query",
        "direct_snapshot without the command",
    ],
)
def test_hooks_are_plain_methods_with_the_base_signature(hook, body):
    namespace = {}
    exec(body, namespace)  # noqa: S102 - test fixtures
    bad = type("Bad", (Psu,), {"model": "bad", hook: namespace[hook]})
    with pytest.raises(TypeError, match=hook):
        check_driver(bad)


def test_the_class_hooks_are_classmethods_and_run_without_an_instance():
    identity = Identity(ROWS[1], "1234567", "9.9")
    assert Fam.untested(identity) == ACME_UNTESTED
    assert Fam.untested(Identity(ROWS[0], "1234567", "2.0")) is None
    assert Fam.parse_firmware(" 2.0 ") == "2.0"
    assert Fam.parse_firmware("  ") is None

    class Picky(Fam):
        @classmethod
        def parse_firmware(cls, field: str) -> str | None:
            return field.removeprefix("FV:") or None

        @classmethod
        def untested(cls, identity: Identity) -> str | None:
            return f"untested {identity.firmware}"

    check_driver(Picky)
    assert Picky.parse_firmware("FV:2.0") == "2.0"
    assert Picky.untested(identity) == "untested 9.9"
    # A class hook must also be a classmethod that takes the base's parameters.
    for body in (
        "@classmethod\ndef untested(cls): return None",
        "@classmethod\ndef parse_firmware(cls): return None",
        "@classmethod\nasync def untested(cls, identity): return None",
        "@staticmethod\ndef untested(identity): return None",
    ):
        namespace = {}
        exec(body, namespace)  # noqa: S102 - test fixtures
        [hook] = [name for name in ("untested", "parse_firmware") if name in namespace]
        bad = type("Bad", (Psu,), {"model": "bad", hook: namespace[hook]})
        with pytest.raises(TypeError, match=hook):
            check_driver(bad)


def test_tool_spec_derives_read_only_and_mark():
    fields = {
        "name": "supply_output_on",
        "title": "Output on",
        "description": "Turns the output on.",
        "input_model": NoArgs,
        "output_model": Reading,
        "effect": Effect.ENERGIZE,
        "read_only": False,
        "always_load": False,
        "handler": _fine,
        "unit": "supply",
        "targets": lambda args: ["supply"],
    }
    spec = ToolSpec(**fields)
    assert spec.marked is True
    with pytest.raises(AttributeError):
        spec.effect = Effect.PASSIVE  # frozen: a tool's effect is static
    with pytest.raises(ValueError, match="read_only"):
        ToolSpec(**fields | {"read_only": True})
    with pytest.raises(ValueError, match="FORBIDDEN"):
        ToolSpec(**fields | {"effect": Effect.FORBIDDEN, "read_only": False})
    with pytest.raises(ValueError, match="supply_"):
        ToolSpec(**fields | {"unit": "psa"})
    with pytest.raises(ValueError, match="name"):
        ToolSpec(**fields | {"name": "output on", "unit": None})
    with pytest.raises(TypeError, match="ToolResult"):
        ToolSpec(**fields | {"output_model": NoArgs})
    assert spec.on_invalid is None  # most tools have no hook for refused arguments
    with pytest.raises(TypeError, match="on_invalid"):
        ToolSpec(**fields | {"on_invalid": "end the grant"})


# The loader


def test_drop_in_driver_file_loads(tmp_path, unit_config):
    path = write_drop_in(tmp_path, "dropin.py", "dropin")
    drivers = load_drivers(tmp_path)
    # The package's own drivers come first, then the drop-ins.
    assert list(drivers) == [*load_drivers(None), "dropin"]
    cls = drivers["dropin"]
    assert issubclass(cls, Driver)
    assert sys.modules[cls.__module__].__file__ == str(path)
    # Loaded under a private name, never its file's: it can't shadow a module.
    assert "dropin" not in sys.modules
    assert cls.__module__.startswith(loader.DROP_IN_PREFIX)
    specs = specs_of(cls(unit_config(driver="dropin")))
    assert list(specs) == ["supply_read"]


@pytest.mark.parametrize(
    ("model", "extra"), [("twin", ""), ("other", '    aliases = ("twin",)\n')]
)
def test_duplicate_model_rejected(tmp_path, model, extra):
    first = write_drop_in(tmp_path, "first.py", "twin")
    second = write_drop_in(tmp_path, "second.py", model, extra=extra)
    with pytest.raises(ConfigError, match="twin") as caught:
        load_drivers(tmp_path)
    assert str(first) in str(caught.value)
    assert str(second) in str(caught.value)
    assert modules_from(tmp_path) == []  # nothing is left half-registered


def test_suffix_marking_must_agree(tmp_path):
    path = write_drop_in(
        tmp_path,
        "marks.py",
        "marks",
        extra='''
    @tool(name="status", title="Status", effect=Effect.ENERGIZE)
    async def status(self, call: CallContext, args: NoArgs) -> Done:
        """Turns something on."""
        return Done()
''',
    )
    with pytest.raises(ConfigError, match="status") as caught:
        load_drivers(tmp_path)
    # It names the first package driver with an unmarked status tool, beside it.
    shipped = next(
        model
        for model, cls in load_drivers(None).items()
        if tool_effects(cls).get("status") is Effect.PASSIVE
    )
    assert f"unmarked in the {shipped} driver" in str(caught.value)
    assert str(path) in str(caught.value)
    assert modules_from(tmp_path) == []


def test_failed_drop_in_registers_nothing(tmp_path):
    write_drop_in(tmp_path, "good.py", "good")
    broken = tmp_path / "broken.py"
    broken.write_text("raise RuntimeError('broken on purpose')\n")
    with pytest.raises(ConfigError, match="broken on purpose") as caught:
        load_drivers(tmp_path)
    assert str(broken) in str(caught.value)
    assert modules_from(tmp_path) == []


def test_a_drop_in_that_exits_is_a_config_error(tmp_path):
    write_drop_in(tmp_path, "good.py", "good")
    exits = tmp_path / "exits.py"
    exits.write_text("import sys\n\nsys.exit(3)\n")
    with pytest.raises(ConfigError, match="SystemExit") as caught:
        load_drivers(tmp_path)
    assert str(exits) in str(caught.value)
    assert modules_from(tmp_path) == []


def test_an_interrupt_while_loading_stays_an_interrupt(tmp_path):
    write_drop_in(tmp_path, "good.py", "good")
    (tmp_path / "stops.py").write_text("raise KeyboardInterrupt\n")
    with pytest.raises(KeyboardInterrupt):
        load_drivers(tmp_path)
    assert modules_from(tmp_path) == []


def test_drop_in_never_shadows_a_module(tmp_path):
    import json

    write_drop_in(tmp_path, "json.py", "jsonpsu")
    drivers = load_drivers(tmp_path)
    assert sys.modules["json"] is json
    assert drivers["jsonpsu"].__module__ != "json"
    assert json.dumps([1]) == "[1]"


def test_a_drop_in_with_a_malformed_tool_fails_at_load(tmp_path):
    path = write_drop_in(
        tmp_path,
        "malformed.py",
        "malformed",
        extra='''
    @tool(name="read_raw", title="Read raw", effect=Effect.PASSIVE)
    async def read_raw(self, call: CallContext, args: dict) -> Done:
        """Takes a dict, not a model."""
        return Done()
''',
    )
    with pytest.raises(ConfigError, match="read_raw") as caught:
        load_drivers(tmp_path)
    assert str(path) in str(caught.value)
    assert modules_from(tmp_path) == []


def test_a_file_without_a_driver_fails(tmp_path):
    (tmp_path / "helper.py").write_text("ANSWER = 42\n")
    with pytest.raises(ConfigError, match="no driver"):
        load_drivers(tmp_path)


def test_a_drop_in_file_name_must_be_an_identifier(tmp_path):
    write_drop_in(tmp_path, "my-driver.py", "mine")
    with pytest.raises(ConfigError, match="my-driver"):
        load_drivers(tmp_path)


def test_abstract_bases_and_imported_drivers_are_not_drivers(tmp_path):
    write_drop_in(
        tmp_path,
        "family.py",
        "member",
        cls="Common",
        extra="""

class Member(Common):
    pass
""",
    )
    # Common sets the model, so Member inherits it: two drivers, one model.
    with pytest.raises(ConfigError, match="member"):
        load_drivers(tmp_path)
    (tmp_path / "family.py").write_text(
        DROP_IN.replace('    model = "MODEL"\n', "").replace("CLASS", "Common")
        + f"""
from {__name__} import Psu


class Member(Common):
    model = "member"
"""
    )
    # A class without a model is an abstract base, and Driver and Psu, imported,
    # are other modules' drivers.
    assert list(load_drivers(tmp_path)) == [*load_drivers(None), "member"]


def test_absent_config_dir_adds_no_drivers(tmp_path):
    assert load_drivers(tmp_path / "missing") == load_drivers(None)
    (tmp_path / "file").write_text("")
    with pytest.raises(ConfigError, match="directory"):
        load_drivers(tmp_path / "file")


def test_package_drivers_are_the_packages_own():
    drivers = load_drivers(None)
    for alias in ("dmm4020", "fluke8808a"):
        assert drivers.pop(alias) is drivers["fluke45"]
    for model, cls in drivers.items():
        assert cls.model == model
        assert cls.__module__.startswith("beamfind.instruments.")
        check_driver(cls)


class FakeEntryPoint:
    def __init__(self, name: str, target: object) -> None:
        self.name = name
        self.value = f"tests:{name}"
        self.target = target

    def load(self) -> object:
        if isinstance(self.target, BaseException):
            raise self.target
        return self.target


def test_entry_point_drivers_load_and_cannot_shadow(monkeypatch, tmp_path):
    entry_points = [FakeEntryPoint("psu", Psu)]
    monkeypatch.setattr(loader, "entry_points", lambda group: entry_points)
    assert load_drivers(None)["testpsu"] is Psu
    write_drop_in(tmp_path, "clash.py", "testpsu")
    with pytest.raises(ConfigError, match="testpsu") as caught:
        load_drivers(tmp_path)
    assert "entry point psu" in str(caught.value)
    entry_points[:] = [FakeEntryPoint("odd", 42)]
    with pytest.raises(ConfigError, match="odd"):
        load_drivers(None)
    entry_points[:] = [FakeEntryPoint("gone", ImportError("no module"))]
    with pytest.raises(ConfigError, match="no module"):
        load_drivers(None)
    entry_points[:] = [FakeEntryPoint("quits", SystemExit(2))]
    with pytest.raises(ConfigError, match="entry point quits.*SystemExit"):
        load_drivers(None)


# The worker's driver double keeps to the base


def _after_self(function):
    names = list(inspect.signature(function).parameters)
    return names[1:] if names[:1] in (["self"], ["cls"]) else names


def test_fake_driver_conforms_to_the_base():
    called = set(re.findall(r"_driver\.(\w+)", WORKERS.read_text()))
    assert called, "the worker calls no hooks?"
    for name in called | {"emergency_off"}:
        assert hasattr(Driver, name), f"the worker calls {name}, which Driver lacks"
        fake = getattr(FakeDriver, name, None)
        if callable(fake):
            # A classmethod on the Driver comes bound (no cls); the fake keeps its
            # instance state, so compare what follows self or cls.
            assert _after_self(fake) == _after_self(getattr(Driver, name)), name


def test_local_key_requires_hand_back(unit_config):
    """Task 31: a driver with a front-panel key that returns it to local has a remote
    mode to leave, so it hands the panel back itself."""
    assert Driver.local_key is None

    class MenuPsu(Psu):
        local_key = "Menu"

    with pytest.raises(TypeError, match="hand_back"):
        check_driver(MenuPsu)

    class BlankKey(Psu):
        local_key = " "

    with pytest.raises(TypeError, match="local_key"):
        check_driver(BlankKey)

    class HandsBack(MenuPsu):
        def hand_back(self, ctx):
            ctx.send("system.local")

    check_driver(HandsBack)
    ctx = Recording()
    assert make_psu(unit_config).hand_back(ctx) is None
    assert ctx.calls == []


def test_write_sequence_frames_its_hooks(unit_config):
    class ObservedFraming(Framing):
        def __init__(self):
            super().__init__()
            self.inside = False
            self.framing_calls = []

        @contextmanager
        def framing(self):
            assert not self.inside
            self.inside = True
            try:
                yield
            finally:
                self.inside = False

        def send(self, entry_id, args=None):
            self.framing_calls.append((entry_id, self.inside))
            super().send(entry_id, args)

    ctx = ObservedFraming()
    driver = Framed(unit_config(driver="framed"))
    with driver.write_sequence(ctx):
        ctx.send("source.voltage")
    assert ctx.framing_calls == [
        ("system.remote", True),
        ("source.voltage", False),
        ("system.local", True),
    ]


# Serial drivers: a unit reached through a USB-serial cable


SERIAL_ROW = ModelRow("TEKTRONIX", "DMM4020", None, False, frozenset())
SERIAL_CATALOG = Path(__file__).parents[1] / "fixtures" / "serial_meter.json"
# A serial unit's own fields, for ``unit_config``: an FTDI cable, the meter's RS-232
# settings, its current jack and its three wiring keys.
SERIAL_UNIT = {
    "name": "meter",
    "driver": "serialmeter",
    "usb_vid": "0403",
    "usb_pid": "6001",
    "usb_serial": "A1B2C3D4",
    "instrument_serial": "1234567",
    "baud": 9600,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
    "current_jack": "10A",
    "limits": {},
    "wiring": {
        "volts": "across CH1 of the supply",
        "current": "nothing",
        "connector": "only the USB-serial cable",
    },
}


def reading_line(line: str) -> bool:
    """The test meter's stream test: a line that reads as a PRINT reading, such as
    ``+1.0123E-3`` or ``+1.0123E-3 VDC``."""
    return re.fullmatch(r"[+-][0-9.]+E[+-][0-9]+( \S+)?", line) is not None


def _simulated_meter(
    unit, state_file, kill_after, stall_after, *, clock=time.monotonic
):
    """The meter at the cable's far end, at the unit's line settings, on ``clock``."""
    return SimDMM4020(
        serial=unit.instrument_serial,
        line_settings=SerialMeter.line_settings_for(unit),
        clock=clock,
    )


class SerialMeter(Driver):
    """A minimal serial driver for these tests: a meter on a USB-serial cable,
    whose every line its prompt answers (``tests/fixtures/serial_meter.json``)."""

    model = "serialmeter"
    models = (SERIAL_ROW,)
    vid = None
    catalog_file = "serial_meter.json"
    family_label = "test meter"
    checked_text = None
    untested_sentence = "It is only for tests."
    transport_kind = "serial"
    line_framing = LineFraming(stream_line=reading_line)
    wiring_keys = frozenset({"volts", "current", "connector"})
    simulator = _simulated_meter

    @classmethod
    def catalog_path(cls) -> Path:
        return SERIAL_CATALOG

    @classmethod
    def open_transport(cls, unit):
        # The tests only simulate it: a route that reaches the real cable here is a
        # wrong turn, so it fails at once rather than searching sysfs.
        raise AssertionError(
            f"{unit.name}: the test meter is only ever simulated; nothing opens its"
            " cable"
        )


# SerialMeter as a drop-in driver file, for a bench file's checks and an App, and
# SERIAL_UNIT's table as a bench file spells it.
SERIAL_DROP_IN = '''\
from tests.instruments.test_base import SerialMeter


class DropInMeter(SerialMeter):
    """The tests' serial driver, as a drop-in file."""

    model = "serialmeter"
'''
SERIAL_UNIT_TABLE = """
[units.meter]
driver = "serialmeter"
usb_vid = "0403"
usb_pid = "6001"
usb_serial = "A1B2C3D4"
instrument_serial = "1234567"
baud = 9600
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
current_jack = "10A"
wiring_date = 2026-12-13

[units.meter.wiring]
volts = "across CH1 of the supply"
current = "nothing"
connector = "only the USB-serial cable"
"""


def test_serial_driver_requires_its_line_and_cable_fields(unit_config):
    meter = SerialMeter(unit_config(**SERIAL_UNIT))
    assert SerialMeter.line_settings_for(meter.unit) == LineSettings(
        baud=9600,
        data_bits=8,
        parity="none",
        stop_bits=1,
        flow_control="none",
        framing=LineFraming(stream_line=reading_line),
    )
    # Every line and cable field, and the cable's own serial.
    for field in SERIAL_FIELDS:
        unit = unit_config(**{**SERIAL_UNIT, field: None})
        with pytest.raises(ConfigError, match=f"leaves out {field}"):
            SerialMeter(unit)
        with pytest.raises(ConfigError, match=field):
            SerialMeter.line_settings_for(unit)
    with pytest.raises(ConfigError, match="leaves out usb_serial"):
        SerialMeter(unit_config(**{**SERIAL_UNIT, "usb_serial": " "}))
    # Flow control the family's framing supports, and exactly its wiring keys.
    with pytest.raises(ConfigError, match="flow_control 'none', not 'rtscts'"):
        SerialMeter(unit_config(**{**SERIAL_UNIT, "flow_control": "rtscts"}))
    wiring = {"volts": "nothing", "probe": "nothing"}
    with pytest.raises(
        ConfigError,
        match="leaves out connector, current and has probe, which it doesn't take",
    ):
        SerialMeter(unit_config(**{**SERIAL_UNIT, "wiring": wiring}))
    # A running unit keeps its cable, its line settings and its current jack.
    for field, value in (("usb_pid", "6015"), ("baud", 19200), ("current_jack", "mA")):
        with pytest.raises(ConfigError, match=f"can't change {field}"):
            meter.replace_unit(unit_config(**{**SERIAL_UNIT, field: value}))
    with pytest.raises(ConfigError, match="no line settings"):
        Psu.line_settings_for(unit_config(**SERIAL_UNIT))

    # The class: its own transport and framing, and no USB IDs or status byte.
    check_driver(SerialMeter)
    for attributes, wanted in (
        ({"open_transport": vars(Driver)["open_transport"]}, "override open_transport"),
        ({"line_framing": None}, "set line_framing"),
        ({"vid": "0403"}, "have vid None"),
        (
            {"vid": "0403", "models": (replace(SERIAL_ROW, pid="6001"),)},
            "have vid None.*; have no row with a pid",
        ),
        ({"stb_mode": StbMode.POLL}, "use StbMode.NONE"),
        ({"no_class_requests": "why"}, "leave no_class_requests None"),
        # An override the worker couldn't call to open a connection.
        ({"open_transport": None}, "make open_transport a classmethod"),
        (
            {"open_transport": classmethod(lambda cls: None)},
            r"make open_transport a classmethod taking \(cls, instrument\)",
        ),
        (
            {"open_transport": staticmethod(lambda unit: None)},
            "make open_transport a classmethod",
        ),
    ):
        bad = type("Bad", (SerialMeter,), {"model": "bad", **attributes})
        with pytest.raises(TypeError, match=f"serial driver, so it must {wanted}"):
            check_driver(bad)
    for attribute, value in (
        ("transport_kind", "rs232"),
        ("line_framing", {"line_ending": b"\r\n"}),
        ("wiring_keys", {"volts"}),
        ("wiring_keys", frozenset({"Volts"})),
    ):
        bad = type("Bad", (SerialMeter,), {"model": "bad", attribute: value})
        with pytest.raises(TypeError, match=attribute):
            check_driver(bad)
    # A sequence for setup says what the driver sends, and setup opens the link alike.
    ctrl_c = IdentitySequence(opening="<clear byte 0x03>")
    opener = classmethod(lambda cls, node, settings, check: None)
    unclear = {
        "line_framing": LineFraming(clear_byte=None),
        "menu_speeds": {"bad": (9600, 4800)},
    }
    manual = {"models": (replace(PSU_ROW, from_manual=True),)}
    psu = make_dataclass("Row", [("profile", str)], bases=(ModelRow,), frozen=True)
    psu = partial(psu, **asdict(PSU_ROW) | {"profile": "a"})
    shared = manual | {
        "models": (psu(from_manual=True), psu(idn_model="b", bench_checked=frozenset()))
    }
    resets = {"quarantine_exit": "reenumeration", "reauthorize_on_quarantine": True}
    for cls, sequence, others, wanted in (
        (SerialMeter, IdentitySequence(), {}, "declare opening='<clear byte 0x03>'"),
        (SerialMeter, ctrl_c, {}, "override open_transport and transport_to together$"),
        (Psu, IdentitySequence(), {"transport_to": opener}, "open_transport and trans"),
        (Psu, IdentitySequence(), {"stb_mode": StbMode.POLL}, "use StbMode.NONE"),
        (SerialMeter, IdentitySequence(), unclear, "menu_speeds only with"),
        # One whose commands come from its manual.
        (Psu, IdentitySequence(opening="a reset"), manual, r"IdentitySequence\(\)"),
        (Psu, IdentitySequence(), manual | {"no_class_requests": "x"}, "a profile"),
        (Psu, IdentitySequence(), manual, "declare no_class_requests"),
        (Psu, IdentitySequence(), shared, "another profile than a"),
        (Psu, IdentitySequence(), manual | resets, "reauthorize_on_quarantine False"),
        (Framed, IdentitySequence(), manual, "implement idle_read"),
    ):
        attributes = {"model": "bad", "identity_sequence": sequence, **others}
        with pytest.raises(TypeError, match=wanted):
            check_driver(type("Bad", (cls,), attributes))
    with pytest.raises(TypeError, match="line_framing must be None"):
        check_driver(
            type("Bad", (Psu,), {"model": "bad", "line_framing": LineFraming()})
        )


@pytest.mark.parametrize("field", [*SERIAL_FIELDS, "current_jack"])
def test_usbtmc_unit_refuses_serial_fields(field, unit_config):
    value = SERIAL_UNIT[field]
    unit = unit_config(driver="testpsu", **{field: value})
    with pytest.raises(
        ConfigError,
        match=f"reaches its instrument by USBTMC, so the bench file can't give {field}",
    ):
        Psu(unit)
    Psu(unit_config(driver="testpsu"))  # with none of them
