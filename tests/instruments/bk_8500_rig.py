"""A simulated BK 8500 or ITECH IT8512+ under the load class's checks: its adapter, and the
answers that the checks put in place of its own.

The checks key those answers by question, and here one question gives the input and the
readings (0x5F), and one SHORT and the test program (0x5E). So the rig says which of them
the driver is asking for (``Asked``). And each answer is made as the load would make it now,
with only the fields changed that it's about: ``<on>`` is its own answer with the input's bit
set."""

import re
from dataclasses import replace
from decimal import Decimal

from bk_log import BKLog, ITECHLog

from beamfind import app as app_module
from beamfind.catalog.model import Catalog
from beamfind.instruments._bk_8500 import BK8500, FramedLoad
from beamfind.instruments._itech_it8500 import ITECHIT8500
from beamfind.instruments.loader import load_drivers
from beamfind.sim.bk_8500 import DONE, NOT_NOW, SimBK8500, as_text
from tests.load import conformance
from tests.load.conformance import Adapter, Numbers, Tap

BENCH = """[units.load]
driver = "bk_8500"
usb_port = "1-2"
usb_vid = "067b"
usb_pid = "2303"
instrument_serial = "1234567"
baud = 9600
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21
unconfirmed = true

[units.load.limits.INPUT]
volts = 30
amps = 2
watts = "none"

[units.load.wiring]
INPUT = "supply CH1"
"""


GRANT = {
    "envelope": {"load": {"INPUT": {"volts": 6, "amps": 0.2}}},
    "minutes": 5,
    "label": "test",
    "notes": [],
}


class Asked(str):
    """A question and what it's for. The same question for something else isn't it."""

    def __new__(cls, text, what):
        self = super().__new__(cls, text)
        self.what = what
        return self

    def __eq__(self, other):
        what = getattr(other, "what", self.what)
        return str.__eq__(self, other) and self.what == what

    def __hash__(self):
        return hash((str(self), self.what))


INPUT, MEASURE = Asked("X5F?", "read_input"), Asked("X5F?", "read_measurements")
SHORT, PROGRAM = Asked("X5E?", "read_short"), Asked("X5E?", "read_test_program")
_USES = {asked.what: asked for asked in (INPUT, MEASURE, SHORT, PROGRAM)}
_NUMBER = {"zero": 0, "one": 1}
_CHOICE = {"on": 1, "off": 0, "volts": 1, "list": 3}


class BKTap(Tap):
    """A ``Tap`` whose answers in ``<>`` are made from the load's own (``changed``)."""

    now = None  # the hook that is asking
    given = None  # what last stood for the answer about the input

    def receive_bytes(self, data, now):
        what = text = as_text(data)
        if text in ("X5F?", "X5E?"):
            direct = MEASURE if MEASURE in self.answers else INPUT
            what = _USES.get(self.now, direct if text == "X5F?" else text)
        self.received.append(what)
        self.times.append(now)
        answers = self.answers.get(what, [None])
        if what == MEASURE and MEASURE not in self.answers and INPUT in self.answers:
            answers = [self.given]  # the same question, so the same answer
        reply = answers.pop(0) if len(answers) > 1 else answers[0]
        if what == INPUT:
            self.given = reply
        if reply is None:
            self.sim.receive_bytes(data, now)
        else:
            self._sent.append((now + 0.010, self.made(reply, what, data[2])))
        if after := self.after.pop(what, None):
            after(self.sim)

    def say(self, data, at=0.0):
        super().say(self.made(data, INPUT, 0x5F), at)

    def made(self, reply, what, code):
        return re.sub(
            rb"<(\w+)>",
            lambda found: self.changed(found[1].decode(), what, code),
            reply,
        )

    def changed(self, name, what, code):
        """The load's own answer to what was asked, but for what the name says. ``no`` is a
        refusal, and any that makes no sense for this question is one too."""
        sim = self.sim
        data = None
        if code == 0x5F and name != "no" and (what, name) != (MEASURE, "local"):
            data = bytearray(sim._state(sim.clock()))
            name = "still" if name == "zero" else name
            if name in ("on", "off", "local", "still"):
                data[12] = data[12] & ~8 | 8 * (name == "on") | 4
                if name != "on":
                    data[4:8] = (2000 * (name == "still")).to_bytes(4, "little")
                if name == "local":
                    data[12] &= ~4
            else:  # 5 V, and what the name says of trips
                amps = 0.1 if name == "trip" else 0
                bits = {"reversed": 1, "trip": 2, "hot": 0x10, "trips": 0x12}
                flags = (bits | {"amps": 4, "watts": 8}).get(name, 0)
                volts = 5700 if name == "high" else 5000
                fields = volts, round(amps * 10000), round(amps * 5000)
                data[:12] = b"".join(field.to_bytes(4, "little") for field in fields)
                data[13:15] = bytes((flags, 0))
        elif code in (0x29, 0x57, 0x5E, 0x83, 0x85) and name in _CHOICE:
            data = bytes((_CHOICE[name],))
        elif name in _NUMBER and code - 1 in SETTINGS:
            scale = SETTINGS[code - 1].scale
            data = (_NUMBER[name] * scale).to_bytes(4, "little")
        if data is None:
            code, data = 0x12, bytes((DONE if name == "done" else NOT_NOW,))
        body = bytes((0xAA, 0, code)) + bytes(data).ljust(22, b"\0")
        return body + bytes((sum(body) % 256,))


class Setting:
    """A setting's command. ``format`` takes the number as people write it."""

    def __init__(self, code, scale):
        self.code, self.scale = code, scale

    def format(self, number):
        return f"X{self.code:02X} {int(Decimal(number) * self.scale)}"


SETTINGS = {
    code: Setting(code, 10000 if code in (0x24, 0x2A, 0x80) else 1000)
    for code in (0x22, 0x24, 0x26, 0x2A, 0x2C, 0x2E, 0x30, 0x80)
}
_SET = dict(zip(("volts", "amps", "watts", "cc", "cv", "cp", "cr"), SETTINGS.values()))


def _make_sim(*, clock, serial):
    sim = SimBK8500(serial=serial, clock=clock)
    sim.observed = BKLog(sim, "load", serial=serial, wall=clock.__self__.wall)
    return sim


def _make_itech(*, clock, serial):
    """Its shutoff was left on at the panel, and its limit for amps doesn't hold, so that
    this shutoff acts."""
    sim = SimBK8500("IT8512+", serial=serial, clock=clock)
    sim.shutoff["on"], sim.amps_limit_holds = 1, False
    sim.observed = ITECHLog(sim, "load", serial=serial, wall=clock.__self__.wall)
    return sim


def _take_panel(sim):
    """Local gives the panel back. No key locks it again, so that's played by hand."""
    if sim.remote:
        sim.panel_local()
    else:
        sim.remote = True


def _switch_on(sim):
    """It says nothing while it starts, so this lasts until it's up."""
    sim.switch_on()
    sim.clock.__self__.sleep(3)


def _restart(sim):
    sim.switch_off()
    _switch_on(sim)


# Where it can't do as an OWON does. The checks that don't know one of these yet fail.
ITS_WAYS = {
    "trip": ("ovp", "high voltage"),
    "trips": "high voltage and high temperature",
    "unread": "The source's voltage couldn't be read.",
    "flags": ("ovp", "ocp", "opp", "otp"),
    "error": "returned an error",
    "ignored": b"<done>",
    "odd": (b"<no>",),
    "wrong_model": "WRONG",
    "other_reads": True,
    "framed": True,
    "starts_unseen": True,
    "reads_in_local": True,
    "warns_beside": True,
    "short_keeps_mode": False,
    "at_once_s": 0.3,
    "reads_s": (3, 0.2),
}
ADAPTER = Adapter(
    family=BK8500,
    make_sim=_make_sim,
    bench=BENCH,
    identify="X6A?",
    remote="X20 1",
    local="X20 0",
    input=INPUT,
    off="X21 0",
    measure=MEASURE,
    mode="X29?",
    setpoints={"cc": "X2B?", "cv": "X2D?", "cp": "X2F?", "cr": "X31?"},
    levels={"volts": "X23?", "amps": "X25?", "watts": "X27?"},
    sense="X57?",
    short=SHORT,
    program=PROGRAM,
    select={"cc": "X28 0", "cv": "X28 1", "cp": "X28 2", "cr": "X28 3"},
    set_value={
        "cc": "X2A 20000",
        "cv": "X2C 30000",
        "cr": "X30 100",
        "cp": "X2E 300000",
    },
    refused=b"<no>",
    switch_short=lambda sim: sim.panel_short(),
    trip_reply=b"<trip>",
    trips_reply=b"<trips>",
    clear_reply=b"<clear>",
    unread_flag=b"<no>",
    zero_level=b"<zero>",
    low_level=b"<one>",
    on_reply=b"<on>",
    off_reply=b"<off>",
    local_reply=b"<local>",
    not_off=(b"<still>", b"<no>"),
    spoiled=None,
    never_replies=(),
    setting=("current", {"amps": 5000}),
    setting_wire="X2A 5000",
    query="X29?",
    on_off=lambda sim: sim.panel_on_off(),
    take_panel=_take_panel,
    restart=_restart,
    switch_off=lambda sim: sim.switch_off(),
    switch_on=_switch_on,
    lose_reply=lambda sim: sim.lose_next_reply(),
    is_remote=lambda sim: sim.remote,
    panel_stop=BK8500.panel_way,
    other_model=lambda sim: setattr(sim, "model", "8502"),
    other_stop="Press its other key.",
    clear="a wait for silence on the serial port",
    on="X21 1",
    set_number=_SET,
    set_source=lambda sim, volts, amps: sim.set_source(volts, amps),
    other_mode=b"<volts>",
    program_reply=b"<list>",
    numbers=Numbers(
        watts=300,
        volts_step=0.01,
        ohms=(0.1, 4000),
        ohms_step="0.01",
        past_ohms=(0.09, 4000.01),
        off_an_ohms_step="0.105",
        few_amps=(4000, 0.001, 0.002),
        levels={"volts": 120, "amps": 30, "watts": 300},
        setpoints={"cc": 0, "cv": 120, "cr": 4000, "cp": 0},
    ),
    words=as_text,
    **{name: how for name, how in ITS_WAYS.items() if name in Adapter.__match_args__},
)


# These come with the checks that know them, as in ``ITS_WAYS``.
ITS_SHUTOFF = {
    "more_sets": ("X80 1100", "X82 1", "X84 1"),
    "more_asked": ("X25?", "X83?", "X85?"),
}
ITS_WATTS = {"watts_step": 0.01}
ITECH = replace(
    ADAPTER,
    family=ITECHIT8500,
    make_sim=_make_itech,
    bench=BENCH.replace('"bk_8500"', '"itech_it8500"'),
    levels=ADAPTER.levels | {"amps": "X81?"},
    set_value=ADAPTER.set_value | {"cr": "X30 50"},
    panel_stop=ITECHIT8500.panel_way,
    other_model=lambda sim: setattr(sim, "model", "IT8511+"),
    numbers=replace(
        ADAPTER.numbers,
        ohms=(0.05, 7500),
        past_ohms=(0.04, 7500.01),
        off_an_ohms_step="0.055",
        few_amps=(2100, 0.002, 0.003),  # at 1 mA its watts would round down to 0
        setpoints=ADAPTER.numbers.setpoints | {"cr": 7500},
        **{n: how for n, how in ITS_WATTS.items() if n in Numbers.__match_args__},
    ),
    **{
        name: how for name, how in ITS_SHUTOFF.items() if name in Adapter.__match_args__
    },
)


def use_bk(monkeypatch, *, confirmed=False, family=BK8500):
    """Load the driver, which isn't offered yet, and have the rig know what each question is
    for. ``confirmed`` is as if somebody had checked this one: grants, and a lost answer is
    dealt with as the class does it."""
    drivers = load_drivers(None) | {family.model: family}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    taps = []

    def tap(sim, words):
        taps.append(BKTap(sim, words))
        return taps[-1]

    monkeypatch.setattr(conformance, "Tap", tap)

    def told(name):
        hook = getattr(FramedLoad, name)

        def asking(driver, ctx):
            taps[-1].now = name
            try:
                return hook(driver, ctx)
            finally:
                taps[-1].now = None

        monkeypatch.setattr(FramedLoad, name, asking)

    for name in _USES:
        told(name)
    monkeypatch.setattr(BKLog, "manual", not confirmed, raising=False)
    if not confirmed:  # and no grant covers it

        async def no_grant(rig, *asked, **how):
            assert (await rig.tool("bench_arm", **GRANT)).is_error

        monkeypatch.setattr(conformance.Rig, "arm", no_grant)
    else:
        checked = {"from_manual": False, "bench_checked": frozenset({"2.03"})}
        rows = tuple(replace(row, **checked) for row in family.models)
        monkeypatch.setattr(family, "models", rows)
        names = " ".join(row.idn_model for row in rows)
        monkeypatch.setattr(family, "checked_text", f"{names} on 2.03")
        monkeypatch.setattr(Catalog, "unverified", lambda *asked, **how: None)
