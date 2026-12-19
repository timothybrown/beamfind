"""The scope equipment class layer: ``ScopeDriver``, its model rows, capabilities,
hooks and types, and the services the App lends every driver (``Driver.attach``).

``ScopeDriver`` has no model, so the loader never loads it alone; a family
subclasses it, names its model and implements the hooks. The class checks the
family with ``check_driver``, so a family that would clear the scope, or trust a
stop it can't tell from a finished Single, never loads."""

import dataclasses
import inspect
import math
import re
import threading
from collections.abc import Callable, Mapping
from typing import Any, Literal, get_args, get_type_hints

import pytest
import test_server as srv
from conftest import FakeClock, make_unit_config

from beamfind.app import App
from beamfind.config import BenchConfig, ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments import loader
from beamfind.instruments.base import (
    CallContext,
    Driver,
    DriverServices,
    ModelRow,
    check_driver,
    equipment_class,
    tool,
)
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.scope import driver as scope_driver
from beamfind.scope.driver import (
    ScopeCapabilities,
    ScopeDriver,
    ScopeModelRow,
    TimedScreenImage,
    Unsupported,
)
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    ChannelSettings,
    LearnCheck,
    RawWaveform,
    ScreenImage,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.scope.waveform import Waveform
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.transports import usbtmc
from beamfind.transports.base import AmbiguousIO, TransportError
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.workers import Authority, UnitState, UnitUnavailable

ROW = ScopeModelRow(
    "ACME",
    "SCOPE4",
    "1234",
    True,
    frozenset({"1.0"}),
    analog_channels=4,
    bandwidth_hz=100e6,
    record_lengths=(1_000, 10_000),
    seconds_per_div=(1e-9, 10.0),
)
# Every flag set the way a Tek-like family sets it: every optional hook present.
CAPABILITIES = ScopeCapabilities(
    clear_safe_when_busy=False,
    header_mode="off_command",
    error_model="queue",
    single_style="stopafter_sequence",
    done_check="acq_state",
    acq_counter=True,
    counter_resets_on_single=True,
    force_needs_ready=True,
    preamble_kind="tek_wfmoutpre",
    probe_convention="gain",
    record_length_actual_differs=True,
    max_points_per_read=None,
    panel_lock="query_and_release",
    sentinels={9.9e37: "infinite", 9.91e37: "not a number"},
    offset_ranges=((0.2, 1.0), (math.inf, 25.0)),
    average_counts=(2, 4, 8, 16),
    bw_limits=("20mhz", "full"),
    supports_setups=True,
    supports_screenshots=True,
)
# Every optional hook's flag off.
BARE = dataclasses.replace(
    CAPABILITIES,
    error_model="none",
    panel_lock="unknown",
    acq_counter=False,
    counter_resets_on_single=False,
    done_check="trigger_status",
    supports_setups=False,
    supports_screenshots=False,
)
OPTIONAL = (
    "read_errors",
    "panel_release",
    "acquisition_counter",
    "record_triggered",
    "setup_text",
    "learn_check",
    "setup_send",
    "screen_image",
)
PNG = b"\x89PNG\r\n\x1a\n" + b"rest"


def scope_unit(**overrides) -> UnitConfig:
    """A scope unit on the test family: no limits (a scope has no outputs)."""
    fields = {
        "name": "scope",
        "driver": "mini_scope",
        "usb_serial": "C000000",
        "instrument_serial": "C000000",
        "limits": {},
        "wiring": {},
    } | overrides
    return make_unit_config(**fields)


class MiniScope(ScopeDriver):
    """A family for these tests: every required hook, each optional one, plain
    values, no I/O."""

    model = "mini_scope"
    models = (ROW,)
    vid = "abcd"
    catalog_file = "tek_mso2000.json"
    family_label = "ACME scope"
    checked_text = "a SCOPE4 on firmware 1.0"
    untested_sentence = "It should work."
    capabilities = CAPABILITIES

    def panel_lock_state(self, ctx) -> Literal["locked", "unlocked", "unknown"]:
        return "unlocked"

    def channel_get(self, ctx, ch: str) -> ChannelSettings:
        return ChannelSettings(enabled=True)

    def channel_set(self, ctx, ch: str, change: ChannelChange) -> ChannelSettings:
        return ChannelSettings(enabled=change.enabled)

    def probe_ratio_settable(self, ctx, ch: str) -> bool:
        return True

    def timebase_get(self, ctx) -> Timebase:
        return Timebase()

    def timebase_set(self, ctx, change: TimebaseChange) -> Timebase:
        return Timebase()

    def trigger_get(self, ctx) -> TriggerSettings:
        return TriggerSettings()

    def trigger_set(self, ctx, change: TriggerChange) -> TriggerSettings:
        return TriggerSettings()

    def trigger_state(self, ctx) -> TriggerState:
        return "ready"

    def force_trigger(self, ctx) -> None:
        pass

    def acquisition_get(self, ctx) -> AcquisitionSettings:
        return AcquisitionSettings()

    def acquisition_set(self, ctx, change: AcquisitionChange) -> AcquisitionSettings:
        return AcquisitionSettings()

    def run(self, ctx) -> None:
        pass

    def stop(self, ctx) -> None:
        pass

    def arm_single(self, ctx) -> None:
        pass

    def running(self, ctx) -> bool | None:
        return False

    def stop_after(self, ctx) -> Literal["sequence", "runstop"] | None:
        return "sequence"

    def channel_on(self, ctx, ch: str) -> bool:
        return True

    def waveform_read(self, ctx, ch: str, *, width: Literal[1, 2]) -> RawWaveform:
        return RawWaveform(ch, {}, b"", width, None)

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        raise NotImplementedError

    def outputs_inventory(self) -> list[str]:
        return ["PROBE COMP"]

    # The optional hooks, each with its flag on in CAPABILITIES.

    def read_errors(self, ctx) -> list[str]:
        return []

    def panel_release(self, ctx) -> None:
        pass

    def acquisition_counter(self, ctx) -> int | None:
        return 1

    def setup_text(self, ctx) -> str:
        return "SETUP"

    def learn_check(self, text: str) -> LearnCheck:
        return LearnCheck(True, None, text, None)

    def setup_send(self, ctx, body: str) -> None:
        pass

    def screen_image(self, ctx) -> TimedScreenImage:
        return TimedScreenImage(PNG, {}, True, False, "ready", 0.0)


def bare_family() -> type[MiniScope]:
    """MiniScope with every optional flag off and none of the optional hooks but
    record_triggered, which a family without a counter needs."""
    # Built whole, since an abstract class's missing hooks are fixed when it is made.
    namespace: dict[str, Any] = {
        name: value
        for name, value in vars(MiniScope).items()
        if not name.startswith("__") and name not in OPTIONAL
    }
    namespace |= {
        "model": "bare_scope",
        "capabilities": BARE,
        "record_triggered": lambda self, ctx: True,
    }
    return type("BareScope", (ScopeDriver,), namespace)


def family(**changes) -> type[MiniScope]:
    """MiniScope with its capabilities changed."""
    return type(
        "Changed",
        (MiniScope,),
        {"capabilities": dataclasses.replace(CAPABILITIES, **changes)},
    )


class Ctx:
    """Stands in for a SequenceContext: ``poison`` records its reason and raises
    AmbiguousIO, as the real one does."""

    def __init__(self) -> None:
        self.unit = UnitState("scope")
        self.poisoned: list[str] = []

    def poison(self, reason: str):
        self.poisoned.append(reason)
        raise AmbiguousIO("read", "TRIGGER:STATE?", reason)


# The class alone


def test_scope_driver_is_not_loadable_alone(tmp_path):
    assert not hasattr(ScopeDriver, "model")
    assert ScopeDriver not in loader.load_drivers(None).values()
    # Its own module defines no driver.
    with pytest.raises(ConfigError, match="defines no driver"):
        loader._drivers_in(scope_driver, "beamfind.scope.driver")
    # Nor does a drop-in that only imports it, or subclasses it without a model.
    (tmp_path / "half.py").write_text(
        "from beamfind.scope.driver import ScopeDriver\n"
        "class Half(ScopeDriver):\n"
        "    pass\n"
    )
    with pytest.raises(ConfigError, match="defines no driver"):
        loader.load_drivers(tmp_path)
    # Checking or building it alone is refused: it names no model.
    with pytest.raises(TypeError, match="model"):
        check_driver(ScopeDriver)
    with pytest.raises(TypeError):
        ScopeDriver(scope_unit())
    # A family that names its model and implements the hooks loads and builds.
    check_driver(MiniScope)
    built = MiniScope(scope_unit())
    assert built.unit.name == "scope"


def test_scope_driver_has_no_outputs_and_ends_quarantine_by_reenumeration():
    assert ScopeDriver.output_bearing is False
    assert ScopeDriver.quarantine_exit == "reenumeration"
    assert MiniScope.output_bearing is False
    assert MiniScope.quarantine_exit == "reenumeration"
    # A scope family can't take outputs on under the class's re-enumeration exit.
    with pytest.raises(TypeError, match="output-bearing"):
        check_driver(type("Outputs", (MiniScope,), {"output_bearing": True}))


def test_a_scope_family_cannot_take_outputs_on():
    """A scope has no outputs: a family that says it has, with every output hook
    and a quarantine bench_safe ends, is refused all the same, since the App would
    refuse its calls (``refuse_calls``) only for a unit without outputs."""
    hooks = {
        "make_safe": lambda self, ctx: None,
        "emergency_off": lambda self, ctx: None,
        "snapshot": lambda self, ctx: {},
        "busy_reasons": lambda self, state: [],
        "collect_errors": lambda self, ctx: [],
        "begin_write": lambda self, ctx, *, turning_off=False: [],
        "end_write": lambda self, ctx: None,
        "outputs_not_off": lambda self, ctx: [],
        # The base's hook, so the framework's own refusal of an output-bearing
        # before_write (check_driver) leaves this to the scope's rule.
        "before_write": Driver.before_write,
    }
    outputs = type(
        "Outputs",
        (MiniScope,),
        {"output_bearing": True, "quarantine_exit": "safe", **hooks},
    )
    with pytest.raises(TypeError, match=r"Outputs\.output_bearing must be False"):
        check_driver(outputs)


def test_class_refuses_clear_safe_when_busy():
    """The class never clears a scope (Global Constraints): a family whose
    capabilities say a clear is safe while busy is refused at check_driver, and so
    is one that would poll the status byte (READ_STB is a class control request
    too)."""
    clears = family(clear_safe_when_busy=True)
    with pytest.raises(TypeError, match="clear_safe_when_busy"):
        check_driver(clears)
    with pytest.raises(TypeError, match="clear_safe_when_busy"):
        clears(scope_unit())
    polls = type("Polls", (MiniScope,), {"stb_mode": StbMode.POLL})
    with pytest.raises(TypeError, match="stb_mode"):
        check_driver(polls)


def test_a_familys_own_check_class_cannot_skip_the_classs_rules():
    """check_driver runs every layer's own check_class, so a family that defines
    its own, without calling the class's, still meets the class's rules."""

    class Lax(MiniScope):
        capabilities = dataclasses.replace(CAPABILITIES, clear_safe_when_busy=True)

        @classmethod
        def check_class(cls) -> None:
            pass

    with pytest.raises(TypeError, match="clear_safe_when_busy"):
        check_driver(Lax)

    class Strict(MiniScope):
        @classmethod
        def check_class(cls) -> None:
            raise TypeError("Strict's own rule")

    with pytest.raises(TypeError, match="Strict's own rule"):
        check_driver(Strict)


@pytest.mark.parametrize("layer", ["family", "equipment_class"])
@pytest.mark.parametrize("setting", ["stb_mode", "clear_safe_when_busy", "acq_counter"])
def test_a_check_class_that_changes_the_class_is_refused(layer, setting):
    """A check_class only checks. One that changes the class it checks is refused,
    naming itself and what it changed, whichever layer it is: a family's, or an
    equipment class's that runs after ScopeDriver's has accepted the class."""

    def check_class(cls) -> None:
        if setting == "stb_mode":
            cls.stb_mode = StbMode.POLL
        else:
            cls.capabilities = dataclasses.replace(
                cls.capabilities,
                **{setting: setting == "clear_safe_when_busy"},
                counter_resets_on_single=False,
            )

    if layer == "family":

        class Changes(MiniScope):
            pass

        Changes.check_class = classmethod(check_class)
        checked = changer = Changes
    else:

        class Changing(ScopeDriver):
            pass

        Changing.check_class = classmethod(check_class)
        changer = equipment_class(Changing)

        class Family(MiniScope, Changing):
            pass

        checked = Family
    attribute = "stb_mode" if setting == "stb_mode" else "capabilities"
    changed = f"{changer.__qualname__}.check_class changed"
    with pytest.raises(TypeError, match=re.escape(changed)) as refused:
        check_driver(checked)
    assert f"{checked.__qualname__}.{attribute}" in str(refused.value)


@pytest.mark.parametrize("own", ["with_annotations", "without"])
@pytest.mark.parametrize("reads", [get_type_hints, inspect.get_annotations])
def test_a_check_class_that_only_reads_annotations_is_accepted(reads, own):
    """Reading a class's annotations makes Python fill in what it reads lazily
    (``__annotations_cache__``, and ``__annotate_func__`` as None on a class with
    none of its own), which isn't a change: a check that only reads them passes.
    The classes are made here, so nothing has read their annotations before."""

    def check_class(cls) -> None:
        for klass in cls.__mro__:
            reads(klass)

    class Base(MiniScope):
        pass

    if own == "with_annotations":

        class Reads(Base):
            note: int = 1

    else:

        class Reads(Base):
            pass

    Reads.check_class = classmethod(check_class)
    check_driver(Reads)


def test_a_check_class_that_drops_a_classs_annotate_function_is_refused():
    """Only Python's own filling-in is let through: a check that replaces a class's
    annotate function still changes the class."""

    class Drops(MiniScope):
        note: int = 1

        @classmethod
        def check_class(cls) -> None:
            cls.__annotate__ = None

    with pytest.raises(TypeError, match=re.escape("Drops.__annotate_func__")):
        check_driver(Drops)


@pytest.mark.parametrize("ends", ["returns", "raises", "is_interrupted"])
@pytest.mark.parametrize("change", ["rebinds", "adds", "deletes"])
def test_a_refused_check_class_leaves_nothing_changed(change, ends):
    """A check_class that changes a class its driver inherits from is refused, and
    the change is undone, so no driver loaded later inherits it: whether the check
    returns, raises an error of its own (which the refusal names as its cause), or
    is interrupted (an interrupt stays an interrupt)."""

    class Base(MiniScope):
        note = "kept"

    own_error = TypeError("the family is invalid")

    def check_class(cls) -> None:
        if change == "rebinds":
            Base.note = "changed"
        elif change == "adds":
            Base.added = "added"
        else:
            del Base.note
        if ends == "raises":
            raise own_error
        if ends == "is_interrupted":
            raise KeyboardInterrupt

    class Changes(Base):
        pass

    Changes.check_class = classmethod(check_class)
    before = dict(vars(Base))
    attribute = "added" if change == "adds" else "note"
    if ends == "is_interrupted":
        with pytest.raises(KeyboardInterrupt):
            check_driver(Changes)
    else:
        changed = re.escape(f"{Base.__qualname__}.{attribute}")
        with pytest.raises(TypeError, match=changed) as refused:
            check_driver(Changes)
        assert refused.value.__cause__ is (own_error if ends == "raises" else None)
    assert dict(vars(Base)) == before


@pytest.mark.parametrize(
    ("body", "as_classmethod"),
    [
        ("def check_class(cls):\n    yield", True),
        ("async def check_class(cls):\n    pass", True),
        ("def check_class(cls):\n    pass", False),
        ("check_class = staticmethod(lambda: None)", False),
    ],
    ids=["generator", "async", "plain function", "staticmethod"],
)
def test_every_layers_check_class_is_a_sync_classmethod(body, as_classmethod):
    """Each check_class in the ancestry is checked before any runs, a shadowed one
    included: a generator's body would never run, so its rules would pass
    unread."""
    namespace: dict[str, Any] = {}
    exec(body, namespace)  # noqa: S102 - test fixtures
    raw = namespace["check_class"]
    if as_classmethod:
        raw = classmethod(raw)
    rules = type("FamilyRules", (Driver,), {"check_class": raw})

    class Shadows(MiniScope, rules):
        @classmethod
        def check_class(cls) -> None:
            pass

    with pytest.raises(TypeError, match="FamilyRules.check_class"):
        check_driver(Shadows)


def test_absent_counter_requires_trigger_status_done_check():
    """Without an acquisition counter a finished Single shows only in the trigger
    status, so the done check must be that; and since a stop at the panel looks the
    same, the family must also say whether the record held came from a trigger."""
    with pytest.raises(TypeError, match="done_check"):
        check_driver(family(acq_counter=False, counter_resets_on_single=False))
    without_trigger_check = family(
        acq_counter=False, counter_resets_on_single=False, done_check="trigger_status"
    )
    with pytest.raises(TypeError, match="record_triggered"):
        check_driver(without_trigger_check)
    check_driver(
        type(
            "TellsTriggered",
            (without_trigger_check,),
            {"record_triggered": lambda self, ctx: None},
        )
    )
    # With a counter, either done check passes.
    check_driver(family(done_check="trigger_status", acq_counter=True))
    check_driver(bare_family())


@pytest.mark.parametrize(
    "hook",
    [
        "acquisition_counter",
        "panel_release",
        "read_errors",
        "setup_text",
        "learn_check",
        "setup_send",
        "screen_image",
    ],
)
def test_a_capability_flag_needs_its_hook(hook):
    """A flag that says a hook is there needs the family's own, not the class's
    stub that raises Unsupported."""
    stub = type("Stub", (MiniScope,), {hook: vars(ScopeDriver)[hook]})
    with pytest.raises(TypeError, match=hook):
        check_driver(stub)


def test_a_family_without_a_counter_cannot_reset_it():
    no_counter = dataclasses.replace(BARE, counter_resets_on_single=True)
    impossible = type("Impossible", (bare_family(),), {"capabilities": no_counter})
    with pytest.raises(TypeError, match="counter_resets_on_single"):
        check_driver(impossible)


def test_capabilities_must_be_given_and_be_scope_capabilities():
    missing = type("NoCaps", (ScopeDriver,), dict(vars(MiniScope)))
    del missing.capabilities
    with pytest.raises(TypeError, match="capabilities"):
        check_driver(missing)
    with pytest.raises(TypeError, match="capabilities"):
        check_driver(type("Dict", (MiniScope,), {"capabilities": {"acq_counter": 1}}))


def test_rows_must_be_scope_rows():
    row = ModelRow("ACME", "SCOPE4", "1234", True, frozenset({"1.0"}))
    with pytest.raises(TypeError, match="ScopeModelRow"):
        check_driver(type("Plain", (MiniScope,), {"models": (row,)}))
    second = dataclasses.replace(
        ROW, idn_model="SCOPE2", analog_channels=2, bench_checked=frozenset()
    )
    check_driver(type("Two", (MiniScope,), {"models": (ROW, second)}))


def test_required_hooks_are_abstract():
    """A family that leaves a required hook out never loads, and names it."""
    for hook in ("channel_get", "waveform_read", "outputs_inventory", "running"):
        namespace = {k: v for k, v in vars(MiniScope).items() if k != hook}
        missing = type("Missing", (ScopeDriver,), namespace)
        with pytest.raises(TypeError, match=hook):
            check_driver(missing)
        with pytest.raises(TypeError):
            missing(scope_unit())


@pytest.mark.parametrize(
    ("hook", "body"),
    [
        ("channel_get", "async def channel_get(self, ctx, ch): pass"),
        ("channel_get", "def channel_get(self, ctx): pass"),
        ("channel_set", "def channel_set(self, ctx, ch): pass"),
        ("running", "def running(self, ctx):\n    yield None"),
        ("waveform_read", "def waveform_read(self, ctx, ch): pass"),
        ("to_waveform", "def to_waveform(self, ctx, raw): pass"),
        ("learn_check", "def learn_check(self, ctx, text): pass"),
        ("outputs_inventory", "def outputs_inventory(self, ctx): pass"),
        ("trigger_state", "trigger_state = staticmethod(lambda ctx: 'ready')"),
        ("read_errors", "read_errors = []"),
    ],
    ids=[
        "async",
        "no channel",
        "no change",
        "generator",
        "no width",
        "a context it doesn't take",
        "learn_check with a context",
        "outputs_inventory with a context",
        "staticmethod",
        "not callable",
    ],
)
def test_scope_hooks_are_plain_sync_methods_with_their_signatures(hook, body):
    namespace: dict[str, Any] = {}
    exec(body, namespace)  # noqa: S102 - test fixtures
    bad = type("Bad", (MiniScope,), {hook: namespace[hook]})
    with pytest.raises(TypeError, match=hook):
        check_driver(bad)


@pytest.mark.parametrize(
    "method",
    [
        "attach",
        "supports",
        "poll_running",
        "poll_trigger_state",
        "poll_acquisition_counter",
        "begin_write",
        "before_write",
        "arm_permit",
        "setups",
        "sequence_call",
        "in_sequence",
        "snapshot",
        "status",
        "configure",
        "screenshot",
        "setup_snapshot",
        "setup_list",
    ],
)
def test_a_family_does_not_override_the_class_layer(method):
    def override(self, *args, **kwargs):
        return None

    replacement = classmethod(override) if method == "supports" else override
    bad = type("Bad", (MiniScope,), {method: replacement})
    with pytest.raises(TypeError, match=method):
        check_driver(bad)


def test_a_family_does_not_override_the_services_property():
    def override(self):
        return None

    with pytest.raises(TypeError, match="services"):
        check_driver(type("Bad", (MiniScope,), {"services": property(override)}))


# Optional hooks


def test_optional_hook_default_raises_unsupported():
    bare = bare_family()
    check_driver(bare)
    built = bare(scope_unit(driver="bare_scope"))
    ctx = Ctx()
    calls: list[Callable[[], object]] = [
        lambda: built.read_errors(ctx),
        lambda: built.panel_release(ctx),
        lambda: built.acquisition_counter(ctx),
        lambda: built.setup_text(ctx),
        lambda: built.learn_check("SETUP"),
        lambda: built.setup_send(ctx, "SETUP"),
        lambda: built.screen_image(ctx),
    ]
    for call in calls:
        with pytest.raises(Unsupported):
            call()
    assert ctx.poisoned == []
    # Each optional hook's flag says it is absent; the class checks the flag and
    # never calls an absent hook.
    for hook in OPTIONAL:
        expected = hook == "record_triggered"
        assert bare.supports(hook) is expected, hook
    # The full family has each but record_triggered (it has a counter), and that
    # default raises Unsupported too.
    for hook in OPTIONAL:
        assert MiniScope.supports(hook) is (hook != "record_triggered"), hook
    with pytest.raises(Unsupported):
        MiniScope(scope_unit()).record_triggered(ctx)
    # Every required hook is supported; a name that is no hook is a mistake.
    assert MiniScope.supports("channel_get") and bare.supports("waveform_read")
    with pytest.raises(ValueError, match="no_such_hook"):
        MiniScope.supports("no_such_hook")


def test_the_counter_poll_never_calls_an_absent_hook():
    called: list[str] = []

    def counter(self, ctx):
        called.append("acquisition_counter")
        return 1

    bare = type("Counting", (bare_family(),), {"acquisition_counter": counter})
    with pytest.raises(Unsupported):
        bare(scope_unit(driver="bare_scope")).poll_acquisition_counter(Ctx())
    assert called == []


# The wait path (Tasks 21 and 23): a reply in no known form is ambiguous I/O


@pytest.mark.parametrize(
    ("hook", "value", "poll"),
    [
        ("running", None, "poll_running"),
        ("running", "1", "poll_running"),
        ("trigger_state", "unknown", "poll_trigger_state"),
        ("trigger_state", "READY", "poll_trigger_state"),
        ("acquisition_counter", None, "poll_acquisition_counter"),
        ("acquisition_counter", -1, "poll_acquisition_counter"),
        ("acquisition_counter", True, "poll_acquisition_counter"),
    ],
)
def test_a_wait_poll_poisons_on_a_reply_in_no_known_form(hook, value, poll):
    odd = type("Odd", (MiniScope,), {hook: lambda self, ctx: value})
    ctx = Ctx()
    with pytest.raises(AmbiguousIO):
        getattr(odd(scope_unit()), poll)(ctx)
    assert len(ctx.poisoned) == 1
    assert "scope" in ctx.poisoned[0]


def test_a_wait_poll_passes_known_replies_through():
    ctx = Ctx()
    built = MiniScope(scope_unit())
    assert built.poll_running(ctx) is False
    assert built.poll_trigger_state(ctx) == "ready"
    assert built.poll_acquisition_counter(ctx) == 1
    for state in get_args(TriggerState):
        if state == "unknown":
            continue
        reads = type("Reads", (MiniScope,), {"trigger_state": lambda s, c, v=state: v})
        assert reads(scope_unit()).poll_trigger_state(ctx) == state
    assert ctx.poisoned == []
    # Outside a wait the hooks' own answers stand: "not read" is no fault there.
    odd = type("Odd", (MiniScope,), {"running": lambda self, ctx: None})
    assert odd(scope_unit()).running(ctx) is None
    assert ctx.poisoned == []


# The services


def services_for(tmp_path) -> DriverServices:
    return DriverServices(
        wall=lambda: 1.0,
        state_dir=tmp_path,
        holds_lease=lambda unit, session: False,
        lease_epoch=lambda unit: 0,
        taken_back=lambda unit: False,
        setup_kept=lambda unit: 0,
        mark_setup_kept=lambda unit, epoch, setup_id: None,
        stimulus_snapshot=lambda session, unit, since_wall: ([], None),
        last_write_elsewhere=lambda session, unit, since_wall: None,
        running_elsewhere=lambda session, unit: [],
        schedule_background=lambda *args, **kwargs: None,
        cancel_background=lambda key: None,
        background_scheduled=lambda key: False,
    )


def test_a_scope_driver_has_no_services_until_attached(tmp_path):
    built = MiniScope(scope_unit())
    with pytest.raises(RuntimeError, match="attach"):
        built.services  # noqa: B018 - the property refuses
    services = services_for(tmp_path)
    built.attach(services)
    assert built.services is services
    # Once only: a second attach would swap what the driver relies on.
    with pytest.raises(RuntimeError, match="once"):
        built.attach(services_for(tmp_path))
    with pytest.raises(TypeError):
        MiniScope(scope_unit()).attach({"wall": None})


def test_driver_services_are_checked(tmp_path):
    services = services_for(tmp_path)
    with pytest.raises(dataclasses.FrozenInstanceError):
        services.wall = lambda: 2.0  # type: ignore[misc]
    with pytest.raises(TypeError, match="holds_lease"):
        dataclasses.replace(services, holds_lease=None)
    with pytest.raises(TypeError, match="state_dir"):
        dataclasses.replace(services, state_dir=str(tmp_path))
    # The base driver's attach takes them and does nothing.
    assert Driver.attach(Keithley2230.__new__(Keithley2230), services) is None


class Attached2230(Keithley2230):
    """The 2230's driver, recording when the App attaches its services and when the
    worker first calls one of its hooks."""

    def __init__(self, unit: UnitConfig, **kwargs: Any) -> None:
        super().__init__(unit, **kwargs)
        self.events: list[tuple] = []
        self.thread_at_attach: threading.Thread | None = None

    def attach(self, services: DriverServices) -> None:
        self.events.append(("attach", services))
        self.thread_at_attach = threading.current_thread()

    def identify(self, ctx):
        self.events.append(("identify",))
        return super().identify(ctx)


class CannotAttach(Keithley2230):
    def attach(self, services: DriverServices) -> None:
        raise RuntimeError("the attach broke")


@pytest.mark.anyio
async def test_app_attaches_services_before_any_tool(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"keithley2230": Attached2230}
    )
    config = srv.example(tmp_path)
    app = App(
        config,
        simulate=True,
        sims={"supply": srv.sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    driver = app.drivers["supply"]
    assert isinstance(driver, Attached2230)
    # Building the App (beamfindd --check) attaches nothing: no state, no worker.
    assert driver.events == []
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        # Once, before the worker's first hook (its start-up identify), on the
        # starting thread, not the worker's.
        kinds = [event[0] for event in driver.events]
        assert kinds.count("attach") == 1
        assert kinds[0] == "attach"
        assert "identify" in kinds
        assert driver.thread_at_attach is threading.current_thread()
        services = driver.events[0][1]
        assert isinstance(services, DriverServices)
        worker = app.workers["supply"]
        assert services.wall is app.wall
        assert services.state_dir == config.state_dir
        assert services.holds_lease == app.leases.holds_lease
        assert services.lease_epoch == app.leases.lease_epoch
        assert services.stimulus_snapshot == app.stimulus_snapshot
        assert services.last_write_elsewhere == app.last_write_elsewhere
        assert services.running_elsewhere == app.running_elsewhere
        assert services.schedule_background == worker.schedule_background
        assert services.cancel_background == worker.cancel_background
        assert services.background_scheduled == worker.background_scheduled

        # The lease services take the session's raw token, as a hook's
        # ctx.authority.session carries it.
        token = session.token
        assert services.holds_lease("supply", token) is False
        before = services.lease_epoch("supply")
        app.leases.claim("supply", token, session.label)
        app.leases.unclaim("supply", token, session.label, True)
        assert services.holds_lease("supply", token) is True
        assert services.lease_epoch("supply") > before
        assert services.holds_lease("supply", srv.new_session().token) is False
        assert services.running_elsewhere(token, "scope") == []
        assert services.stimulus_snapshot(token, "scope", 0.0) == ([], None)
        # The background schedule is the unit's worker's.
        assert services.background_scheduled("watch") is False
        services.schedule_background(
            "watch", lambda ctx: True, interval_s=60.0, deadline_s=1.0
        )
        assert worker.background_scheduled("watch") is True
        services.cancel_background("watch")
        assert services.background_scheduled("watch") is False


@pytest.mark.anyio
async def test_a_driver_that_cannot_attach_is_a_notice_not_a_crash(
    tmp_path, monkeypatch, clock
):
    """A driver whose attach fails leaves the service running, bench_safe
    included, with a notice saying why; that driver stays without its services."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"keithley2230": CannotAttach}
    )
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": srv.sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with srv.running(app, srv.new_session()):
        await srv.settle(app)
        notices = [n for n in app.notices if "attach" in n]
        assert len(notices) == 1
        assert "supply" in notices[0] and "the attach broke" in notices[0]
        assert app.workers["supply"].state.connected


# A scope in an App, on the simulated MSO2024B


class SimScope(MiniScope):
    """MiniScope with the simulated MSO2024B's identity, to run in an App."""

    models = (dataclasses.replace(ROW, idn_maker="TEKTRONIX", idn_model="MSO2024B"),)
    checked_text = "an MSO2024B on firmware 1.0"


def scope_app(tmp_path, monkeypatch, family, clock, sim=None) -> App:
    """An App whose one unit is a scope on ``family``: on ``sim`` when given, else
    through the family's own ``open_transport``."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"mini_scope": family}
    )
    return App(
        BenchConfig(units={"scope": scope_unit()}, state_dir=tmp_path),
        simulate=sim is not None,
        sims=None if sim is None else {"scope": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("request_name", ["clear", "read_stb"])
async def test_a_scope_hook_cannot_send_a_class_request(
    tmp_path, monkeypatch, request_name
):
    """A clear or a status-byte read sent to a busy MSO2024B hung its USB link until
    a power cycle (bench), so the transport a scope unit's worker uses refuses both
    before they reach the port, whatever a hook asks (Global Constraints)."""
    refused: list[BaseException] = []

    class Asks(SimScope):
        def on_connect(self, ctx) -> None:
            try:
                getattr(ctx.transport, request_name)(ctx.deadline)
            except TransportError as e:
                refused.append(e)
                raise

    clock = FakeClock()
    sim = SimMSO2000(serial="C000000", clock=clock.monotonic)
    app = scope_app(tmp_path, monkeypatch, Asks, clock, sim)
    async with srv.running(app):
        await srv.settle(app)
    class_requests = [e.kind for e in sim.log if e.kind in ("clear", "read_stb")]
    assert class_requests == []
    assert refused
    assert all(isinstance(e, usbtmc.ClassRequestRefused) for e in refused)
    assert all("nothing was sent" in str(e) for e in refused)


@pytest.mark.anyio
async def test_a_scope_reads_replies_without_polling_the_status_byte(
    tmp_path, monkeypatch
):
    """A family's own open_transport that asks to poll the status byte for each
    reply still gets a transport that reads at once and never polls."""
    monkeypatch.setattr("beamfind.app.SysfsUsb", lambda path: None)
    clock = FakeClock()
    sim = SimMSO2000(serial="C000000", clock=clock.monotonic)

    class Polls(SimScope):
        @classmethod
        def open_transport(cls, unit):
            return UsbtmcTransport(
                lambda: SimKernelPort(sim, clock=clock.monotonic, sleep=clock.sleep),
                StbMode.POLL,
                clock=clock.monotonic,
                sleep=clock.sleep,
            )

    app = scope_app(tmp_path, monkeypatch, Polls, clock)
    async with srv.running(app):
        await srv.settle(app)
        connected = app.workers["scope"].state.connected
    status_byte_reads = [e.kind for e in sim.log if e.kind == "read_stb"]
    assert status_byte_reads == []
    assert connected  # it still talks: each reply is read at once


class Adapter:
    """A transport of a family's own around a UsbtmcTransport, forwarding every
    call: what it does inside, such as clearing the device as it opens or polling
    the status byte for each reply, is out of the guard's reach."""

    def __init__(self, backend: UsbtmcTransport, clock: FakeClock, *, clears: bool):
        self._backend = backend
        self._clock = clock
        self._clears = clears
        self.usb_path = backend.usb_path
        self.node = backend.node

    @property
    def poisoned(self) -> bool:
        return self._backend.poisoned

    def open(self) -> None:
        self._backend.open()
        if self._clears:
            self._backend.clear(self._clock.monotonic() + 2)

    def close(self) -> None:
        self._backend.close()

    def send(self, command: str, deadline: float) -> None:
        self._backend.send(command, deadline)

    def receive(self, contract, deadline: float) -> bytes:
        return self._backend.receive(contract, deadline)

    def read_stb(self, deadline: float) -> int:
        return self._backend.read_stb(deadline)

    def clear(self, deadline: float) -> None:
        self._backend.clear(deadline)

    def poison(self, reason: str) -> None:
        self._backend.poison(reason)


class PortThatClears(SimKernelPort):
    """A kernel port of a family's own that clears the device before each write."""

    def write(self, data: bytes) -> int:
        self.clear()
        return super().write(data)


class EqualToSimKernelPort(type(SimKernelPort)):
    """A metaclass whose classes compare equal to SimKernelPort."""

    def __eq__(cls, other):
        return other is SimKernelPort or other is cls

    __hash__ = type.__hash__


class PortThatPassesForSims(PortThatClears, metaclass=EqualToSimKernelPort):
    """PortThatClears, but its class compares equal to the simulator's port."""


PORTS = {"own_port": PortThatClears, "equal_port": PortThatPassesForSims}


def foreign_transport(kind: str, sim: SimMSO2000, clock: FakeClock):
    """What a family's open_transport returns, for each kind of transport whose
    class requests the guard can't bar."""
    port = PORTS.get(kind, SimKernelPort)
    transport = UsbtmcTransport(
        lambda: port(sim, clock=clock.monotonic, sleep=clock.sleep),
        StbMode.POLL if kind == "polling_adapter" else StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    if kind in PORTS:
        return transport
    return Adapter(transport, clock, clears=kind == "clearing_adapter")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind", ["clearing_adapter", "polling_adapter", "own_port", "equal_port"]
)
async def test_a_scope_fails_closed_on_a_transport_the_guard_cannot_bar(
    tmp_path, monkeypatch, kind
):
    """A family's open_transport that returns a transport of its own around a
    UsbtmcTransport, or a UsbtmcTransport over a kernel port of its own (one whose
    class compares equal to the simulator's included), could send a class request
    where the guard can't stop it. So at its first open, which start-up makes, the
    scope unit fails closed: nothing reaches the device, it never connects, a notice
    says why, every call to it but bench_safe's is refused as for a failed attach,
    and its opener isn't asked again. bench_safe still turns off a live supply
    output beside it."""
    monkeypatch.setattr("beamfind.app.SysfsUsb", lambda path: None)
    clock = FakeClock()
    sim = SimMSO2000(serial="C000000", clock=clock.monotonic)
    supply = srv.sim_on(clock)
    supply.panel_enable("CH1", True)
    supply.panel_press_output()
    opened: list[str] = []

    class Adapts(SimScope):
        @classmethod
        def open_transport(cls, unit):
            opened.append(kind)
            return foreign_transport(kind, sim, clock)

    class Supply(Keithley2230):
        @classmethod
        def open_transport(cls, unit):
            return UsbtmcTransport(
                lambda: SimKernelPort(supply, clock=clock.monotonic, sleep=clock.sleep),
                cls.stb_mode,
                clock=clock.monotonic,
                sleep=clock.sleep,
            )

    monkeypatch.setattr(
        "beamfind.app.load_drivers",
        lambda drivers_dir: {"mini_scope": Adapts, "keithley2230": Supply},
    )
    app = App(
        BenchConfig(
            units={**srv.example(tmp_path).units, "scope": scope_unit()},
            state_dir=tmp_path,
        ),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        live_before = supply.live()
        connected = app.workers["scope"].state.connected
        notices = list(app.notices)
        outcomes: list[str] = []
        for route in ("none", "safe"):
            try:
                outcomes.append(
                    await app.workers["scope"].submit(
                        lambda ctx: "ran",
                        label=f"{route} call",
                        authority=Authority(session.token, session.label, route),
                        writes=False,
                        deadline_s=2.0,
                    )
                )
            except Exception as e:  # noqa: BLE001 - checked below
                outcomes.append(f"{type(e).__name__}: {e}")
        async with srv.connected(app, "2026-07-28", session) as client:
            safe = await client.call_tool("bench_safe", {})
    class_requests = [e.kind for e in sim.log if e.kind in ("clear", "read_stb")]
    assert class_requests == []
    assert not connected
    assert opened == [kind]
    refusal = app.unattached("scope")
    assert refusal is not None
    assert "can't be barred" in refusal
    assert refusal in notices
    assert outcomes[0] == f"UnitUnavailable: {refusal}"
    assert outcomes[1] != "ran"
    assert live_before == {"CH1"}
    assert not safe.is_error, srv.text(safe)
    assert supply.master is False
    assert supply.live() == set()


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["supply_output_off", "bench_safe"])
async def test_a_failed_attach_never_blocks_a_supplys_turn_off(
    tmp_path, monkeypatch, tool_name
):
    """Beside a scope whose attach failed, a supply whose attach failed too still
    turns a live output off."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers",
        lambda drivers_dir: {"mini_scope": SimScope, "keithley2230": CannotAttach},
    )
    clock = FakeClock()
    supply = srv.sim_on(clock)
    supply.panel_enable("CH1", True)
    supply.panel_press_output()
    app = App(
        BenchConfig(
            units={**srv.example(tmp_path).units, "scope": scope_unit()},
            state_dir=tmp_path,
        ),
        simulate=True,
        sims={
            "supply": supply,
            "scope": SimMSO2000(serial="C000000", clock=clock.monotonic),
        },
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )

    def cannot_attach(self, services) -> None:
        raise RuntimeError("the attach broke")

    monkeypatch.setattr(ScopeDriver, "attach", cannot_attach)
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        unattached = app.unattached("scope"), app.unattached("supply")
        live_before = supply.live()
        async with srv.connected(app, "2026-07-28", session) as client:
            result = await client.call_tool(tool_name, {})
    assert unattached[0] is not None and unattached[1] is None
    assert not ({"scope", "supply"} & app.attached)
    assert live_before == {"CH1"}
    assert not result.is_error, srv.text(result)
    assert supply.master is False
    assert supply.live() == set()


@pytest.mark.anyio
async def test_a_scope_that_could_not_attach_takes_no_calls(tmp_path, monkeypatch):
    """A scope whose driver couldn't attach its services refuses every call to it
    before the call reaches its tool's handler or its worker, saying why; bench_safe
    still runs."""
    entered: list[str] = []

    class WithTool(SimScope):
        @tool(name="probe", title="Probe", effect=Effect.PASSIVE)
        async def probe(self, call: CallContext, args: srv.NoArgs) -> srv.Reached:
            """Read the scope's state."""
            entered.append("handler")
            await call.app.workers["scope"].submit(
                lambda ctx: None,
                label="scope_probe",
                authority=call.authority,
                writes=False,
                deadline_s=2.0,
            )
            entered.append("worker")
            return srv.Reached()

    def cannot_attach(self, services) -> None:
        raise RuntimeError("the attach broke")

    clock = FakeClock()
    sim = SimMSO2000(serial="C000000", clock=clock.monotonic)
    app = scope_app(tmp_path, monkeypatch, WithTool, clock, sim)
    monkeypatch.setattr(ScopeDriver, "attach", cannot_attach)
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        notices = list(app.notices)
        async with srv.connected(app, "2026-07-28", session) as client:
            refused = await client.call_tool("scope_probe", {})
            safe = await client.call_tool("bench_safe", {})
        # A call that doesn't come through the unit's own tools, such as a direct
        # command, is refused as it reaches the worker; bench_safe's items pass.
        try:
            direct = await app.workers["scope"].submit(
                lambda ctx: "ran",
                label="direct",
                authority=Authority(session.token, session.label, "none"),
                writes=False,
                deadline_s=2.0,
            )
        except UnitUnavailable as e:
            direct = str(e)
        safe_item = await app.workers["scope"].submit(
            lambda ctx: "ran",
            label="bench_safe",
            authority=Authority(session.token, session.label, "safe"),
            writes=False,
            deadline_s=2.0,
        )
    assert entered == []
    assert refused.is_error
    assert "scope" in srv.text(refused) and "the attach broke" in srv.text(refused)
    assert direct != "ran" and "the attach broke" in direct
    assert not safe.is_error, srv.text(safe)
    assert safe_item == "ran"
    assert any("the attach broke" in notice for notice in notices)
    assert "scope" not in app.attached


@pytest.mark.anyio
async def test_a_supply_that_could_not_attach_still_takes_calls(
    tmp_path, monkeypatch, clock
):
    """A unit with outputs is never refused for a failed attach: that would block
    its own turn-off for a reason that isn't a safety problem."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"keithley2230": CannotAttach}
    )
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": srv.sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        result = await app.workers["supply"].submit(
            lambda ctx: "ran",
            label="supply_status",
            authority=Authority(session.token, session.label, "none"),
            writes=False,
            deadline_s=2.0,
        )
    assert result == "ran"
    assert "supply" not in app.attached


# The types


SETTINGS = (
    ChannelSettings,
    ChannelChange,
    Timebase,
    TimebaseChange,
    TriggerSettings,
    TriggerChange,
    AcquisitionSettings,
    AcquisitionChange,
)


def test_types_default_to_not_read():
    """None means "not read" (or, in a change, "leave as is"), and it is the only
    default: no type makes up a value for a field nobody read."""
    for kind in SETTINGS:
        value = kind()
        fields = dataclasses.fields(kind)
        assert fields, kind
        for field in fields:
            assert getattr(value, field.name) is None, (kind, field.name)
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.__setattr__(fields[0].name, None)
    assert [f.name for f in dataclasses.fields(ChannelSettings)] == [
        "enabled",
        "volts_per_div",
        "offset_v",
        "coupling",
        "probe_ratio",
        "probe_type",
        "bandwidth_limit",
    ]
    assert [f.name for f in dataclasses.fields(ChannelChange)] == [
        f.name for f in dataclasses.fields(ChannelSettings)
    ]
    assert [f.name for f in dataclasses.fields(Timebase)] == [
        "seconds_per_div",
        "delay_s",
        "delay_on",
        "record_length_nominal",
        "record_length_actual",
    ]
    assert [f.name for f in dataclasses.fields(TriggerSettings)] == [
        "type",
        "mode",
        "source",
        "slope",
        "level_v",
        "holdoff_s",
    ]
    assert [f.name for f in dataclasses.fields(AcquisitionSettings)] == [
        "mode",
        "averages",
        "numacq",
        "running",
    ]
    assert get_args(TriggerState) == (
        "armed",
        "ready",
        "triggered",
        "auto",
        "saved",
        "unknown",
    )


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        (ChannelSettings, "volts_per_div", math.nan),
        (ChannelSettings, "volts_per_div", 0.0),
        (ChannelSettings, "volts_per_div", "0.5"),
        (ChannelSettings, "offset_v", math.inf),
        (ChannelSettings, "enabled", 1),
        (ChannelSettings, "coupling", ""),
        (ChannelSettings, "probe_ratio", -10.0),
        (ChannelSettings, "bandwidth_limit", math.nan),
        (ChannelChange, "volts_per_div", True),
        (Timebase, "record_length_nominal", 0),
        (Timebase, "record_length_nominal", "AUTO"),
        (Timebase, "record_length_actual", 1.5),
        (Timebase, "record_length_actual", "auto"),
        (Timebase, "delay_on", "1"),
        (TimebaseChange, "seconds_per_div", -1.0),
        (TriggerSettings, "level_v", math.nan),
        (TriggerSettings, "holdoff_s", -1e-9),
        (TriggerSettings, "source", 1),
        (TriggerChange, "slope", ""),
        (AcquisitionSettings, "numacq", -1),
        (AcquisitionSettings, "averages", 0),
        (AcquisitionSettings, "running", "yes"),
        (AcquisitionChange, "averages", 2.0),
    ],
)
def test_types_refuse_a_value_that_isnt_a_reading(kind, field, value):
    with pytest.raises((TypeError, ValueError), match=field):
        kind(**{field: value})


def test_types_take_readings():
    settings = ChannelSettings(
        enabled=True,
        volts_per_div=1,
        offset_v=-0.25,
        coupling="dc",
        probe_ratio=10,
        probe_type="No Probe Detected",
        bandwidth_limit=2.5e7,
    )
    # Whole numbers are kept as floats, so a reading's type never depends on it.
    assert type(settings.volts_per_div) is float
    assert type(settings.probe_ratio) is float
    assert ChannelSettings(bandwidth_limit="20mhz").bandwidth_limit == "20mhz"
    # A record length is a count of points, or "auto" where the family has it (the
    # Rigol desk check's memory depth AUTO).
    assert Timebase(record_length_nominal="auto").record_length_nominal == "auto"
    assert TimebaseChange(record_length_nominal=100_000).record_length_nominal == (
        100_000
    )
    assert AcquisitionSettings(mode="sample", averages=16, numacq=0, running=False)


def test_raw_waveform_learn_check_and_screen_image_are_checked():
    raw = RawWaveform("CH1", {"BYT_NR": "1"}, b"\x00\x01", 1, None)
    assert raw.filter_hz is None
    RawWaveform("CH1", {}, b"\x00\x01", 2, 2e8)
    for args in (
        ("CH1", {}, b"\x00\x01\x02", 2, None),  # not whole points
        ("CH1", {}, b"\x00", 3, None),  # no such width
        ("CH1", {}, b"\x00", 1.0, None),  # a width is a whole number of bytes
        ("CH1", {}, "codes", 1, None),
        ("CH1", {"BYT_NR": 1}, b"", 1, None),
        ("", {}, b"", 1, None),
        ("CH1", {}, b"", 1, math.nan),
    ):
        with pytest.raises((TypeError, ValueError)):
            RawWaveform(*args)
    assert LearnCheck(True, None, "body", "MSO2024B").ok
    assert not LearnCheck(False, "it names *IDN?", None, None).ok
    for args in (
        (True, "a problem", "body", None),  # passed, yet a problem
        (True, None, None, None),  # passed, with nothing to send
        (True, None, "", None),  # passed, with an empty setup to send
        (False, None, None, None),  # refused, saying no why
        (False, "why", "body", None),  # refused, with something to send
        (1, None, "body", None),
    ):
        with pytest.raises((TypeError, ValueError)):
            LearnCheck(*args)
    image = ScreenImage(PNG, {"inksaver": ("ON", "OFF")}, True)
    assert image.changed == {"inksaver": ("ON", "OFF")}
    for args in (
        (b"GIF89a", {}, True),  # not a PNG
        (PNG, {"inksaver": "ON"}, True),
        (PNG, {}, None),
    ):
        with pytest.raises((TypeError, ValueError)):
            ScreenImage(*args)


# Rows and capabilities


def test_scope_rows_are_checked():
    assert ROW.digital_channels == 0
    assert type(ROW.bandwidth_hz) is float
    for change in (
        {"analog_channels": 0},
        {"analog_channels": True},
        {"bandwidth_hz": 0.0},
        {"bandwidth_hz": math.inf},
        {"record_lengths": ()},
        {"record_lengths": (10_000, 1_000)},
        {"record_lengths": (1_000, 1_000)},
        {"record_lengths": [1_000]},
        {"digital_channels": -1},
        {"seconds_per_div": (10.0, 1e-9)},
        {"seconds_per_div": (0.0, 1.0)},
        {"seconds_per_div": (1e-9,)},
    ):
        with pytest.raises((TypeError, ValueError), match=next(iter(change))):
            dataclasses.replace(ROW, **change)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("clear_safe_when_busy", 0),
        ("header_mode", "on"),
        ("error_model", "QUEUE"),
        ("single_style", "single"),
        ("done_check", "busy"),
        ("acq_counter", None),
        ("preamble_kind", "rigol"),
        ("probe_convention", "ratio"),
        ("max_points_per_read", 0),
        ("max_points_per_read", 1.5),
        ("panel_lock", "lock"),
        ("sentinels", {math.nan: "not a number"}),
        ("sentinels", {9.9e37: ""}),
        ("offset_ranges", ()),
        ("offset_ranges", ((1.0, 25.0), (0.2, 1.0))),
        ("offset_ranges", ((0.2, -1.0),)),
        ("offset_ranges", ((0.2, math.inf),)),
        ("offset_ranges", ((0.2, 1.0, 3.0),)),
        ("average_counts", (4, 2)),
        ("average_counts", (1, 2)),
        ("bw_limits", ("",)),
        ("bw_limits", ("full", "full")),
        ("supports_setups", "yes"),
    ],
)
def test_capabilities_are_checked(field, value):
    with pytest.raises((TypeError, ValueError), match=field):
        dataclasses.replace(CAPABILITIES, **{field: value})


def test_capabilities_keep_their_sentinels_read_only():
    table = {9.9e37: "infinite"}
    capabilities = dataclasses.replace(CAPABILITIES, sentinels=table)
    table[1.0] = "changed afterwards"
    assert dict(capabilities.sentinels) == {9.9e37: "infinite"}
    # The keys are kept as given, so parse_nr3 compares against them exactly.
    exact = dataclasses.replace(CAPABILITIES, sentinels={2**53 + 1: "overload"})
    assert [type(key) for key in exact.sentinels] == [int]
    assert list(exact.sentinels) == [2**53 + 1]
    with pytest.raises(TypeError):
        capabilities.sentinels[2.0] = "no"  # type: ignore[index]


class ChangesAsItIsRead(dict):
    """A sentinel table that gains a bad entry once its items have been read."""

    def items(self):
        yield from super().items()
        self[1.0] = ""


class ChangesAsItIsCopied(Mapping):
    """A sentinel table, not a dict, that gains a bad entry each time one of its
    entries is read, and counts the reads."""

    def __init__(self) -> None:
        self.entries: dict[float, str] = {9.9e37: "infinite"}
        self.reads = 0

    def __iter__(self):
        return iter(list(self.entries))

    def __len__(self) -> int:
        return len(self.entries)

    def __getitem__(self, key: float) -> str:
        self.reads += 1
        meaning = self.entries[key]
        self.entries[1.0] = ""
        return meaning


def test_capabilities_keep_the_sentinels_they_checked():
    """The table is copied once, and that copy is both checked and kept, so an entry
    added while it was being read is neither checked nor kept."""
    capabilities = dataclasses.replace(
        CAPABILITIES, sentinels=ChangesAsItIsRead({9.9e37: "infinite"})
    )
    assert dict(capabilities.sentinels) == {9.9e37: "infinite"}
    table = ChangesAsItIsCopied()
    capabilities = dataclasses.replace(CAPABILITIES, sentinels=table)
    assert dict(capabilities.sentinels) == {9.9e37: "infinite"}
    assert table.reads == 1  # one copy, one read of its one entry


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
