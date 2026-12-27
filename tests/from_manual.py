"""An instrument that nobody on the project owns, on a driver written from its manual.

It's the AFG2021's simulator under an invented name, with a second output. ``Acme`` runs
the generator class's real stops over a plain USBTMC link, as a new family would. Its
catalog has every bench record of the AFG2021's, which count for nothing here, and cites
a manual's page for each command but those in ``NOT_CITED``."""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields, replace
from itertools import product
from types import SimpleNamespace

from beamfind import app as app_module
from beamfind import daemon, setup_tools
from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.tek_afg import AFG2021, TekAFGFamily, _AFGRow
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.transports.open import Usbtmc
from tests.conftest import FakeClock
from tests.scope.conformance import DeviceTap
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle

PAGE = "Acme PG p. 7"
FIRMWARE = "3.0"
# The form's entry and kind -> what it has in place of its page.
NOT_CITED = {
    ("source.phase", "set"): {},
    ("system.version", "query"): {},
    ("common.opt", "query"): {"another": {"*OPT?": "Another PG p. 9"}},
    ("trace.data", "set"): {},
    ("screen.read", "query"): {},
    ("screen.print", "set"): {},
}
ENTRY = """
[units.acme]
driver = "acme"
usb_serial = "A1"
instrument_serial = "1234567"
wiring_date = 2026-12-23
{line}
[units.acme.limits]
CH1 = {{ high = 1.0, low = -1.0, load = "high_z" }}
CH2 = {{ high = 1.0, low = -1.0, load = "high_z" }}

[units.acme.wiring]
CH1 = "scope CH1"
"""


@dataclass(frozen=True)
class AcmeRow(_AFGRow):
    profile: str


ROW = AcmeRow(
    **{field.name: getattr(AFG2021, field.name) for field in fields(AFG2021)}
    | {
        "idn_maker": "ACME",
        "idn_model": "AFG9999",
        "pid": "9999",
        "name_seen": False,
        "bench_checked": frozenset(),
        "channels": ("CH1", "CH2"),
        "from_manual": True,
        "profile": "acme",
    }
)


class SimAcme(SimTekAFG):
    """``second_on`` is its second output. ``cleared`` counts the USBTMC clears, and one
    puts the link back in step if ``clear_helps``."""

    second_on = False
    cleared = 0
    clear_helps = True

    def handle(self, message):
        if not message.startswith(b"OUTPut2"):
            return super().handle(message)
        first, self.output_on = self.output_on, self.second_on
        super().handle(message.replace(b"OUTPut2", b"OUTPut1"))
        self.second_on, self.output_on = self.output_on, first

    def _q_idn(self, unit):
        return super()._q_idn(unit).replace("TEKTRONIX,AFG2021", "ACME,AFG9999")

    def in_step(self):
        self._requests.clear()
        self._endpoint.clear()
        self._reply = None

    def clear(self):
        self.cleared += 1
        if self.clear_helps:
            self.in_step()


class Acme(TekAFGFamily):
    model = "acme"
    models = (ROW,)
    family_label = "Acme"
    checked_text = None
    reached_by = (Usbtmc(),)
    identity_sequence = IdentitySequence()
    no_class_requests = "no clear is sent to it: nobody has seen what one does there"

    def _check_channel(self, channel):
        assert channel in ROW.channels

    def read_output(self, ctx, channel):
        reply = ctx.query("output.state", {"x": int(channel[-1])})
        return self.output_state(reply, channel)

    def send_off(self, ctx, channel):
        ctx.send("output.state", {"x": int(channel[-1]), "state": False})

    def send_on(self, ctx, channel):
        assert ctx.op_id is not None
        ctx.send("output.state", {"x": int(channel[-1]), "state": True})

    def output_entry(self, entry_id, args):
        return f"CH{args['x']}" if entry_id == "output.state" else None


class Confirmed(Acme):
    """Somebody has confirmed it on ``FIRMWARE``, and on no other."""

    models = (replace(ROW, bench_checked=frozenset({FIRMWARE})),)
    checked_text = f"an AFG9999 on firmware {FIRMWARE}"
    identity_sequence = IdentitySequence()


class ByAnUntriedLink(Confirmed):
    """The same, and nobody has tried the driver over its link."""

    reached_by = (Usbtmc(untried=True),)
    identity_sequence = IdentitySequence()


def write_catalog(folder, recorded):
    """The AFG2021's catalog with Acme's pages, and its index, in ``folder``. If
    ``recorded``, each query cited has its bench record too, as once it's confirmed."""
    source = TekAFGFamily.catalog_path()
    catalog = json.loads(source.read_text())
    form = {"effect": "PASSIVE", "reply": "block", "verified_on_bench": "an AFG2021"}
    entry = {"page": "9", "group": "Screen", "description": "A test form."}
    catalog["entries"] += [
        {
            **entry,
            "id": "screen.read",
            "header": "SCReen",
            "pattern": "SCReen",
            "query": form | {"wire": "SCReen?"},
        },
        {
            **entry,
            "id": "screen.print",
            "header": "SCReen:PRINt",
            "pattern": "SCReen:PRINt",
            "set": form | {"wire": "SCReen:PRINt", "internal": "a test form"},
        },
    ]
    for entry in catalog["entries"]:
        if entry["id"] == "output.state":
            entry["infixes"] = {"x": [1, 2]}
        infixes = entry.get("infixes", {})
        ends = [sorted(set(ends)) for ends in infixes.values()]
        if not recorded and entry["id"] in ("common.idn", "common.stb"):
            del entry["query"]["verified_on_bench"]  # the manual alone has them
        for kind in ("set", "query"):
            if not (form := entry.get(kind)):
                continue
            pages = {}
            for at in product(*ends):
                text = form["wire"]
                for name, number in zip(infixes, at, strict=True):
                    text = text.replace(f"{{{name}}}", str(number))
                pages[text] = PAGE
            cited = NOT_CITED.get((entry["id"], kind), {"acme": pages})
            form["manual_by_profile"] = cited
            if recorded and kind == "query" and "acme" in cited:
                del form["verified_on_bench"]
                form["verified_by_profile"] = {"acme": dict.fromkeys(pages, "a report")}
    path = folder / "acme.json"
    path.write_text(json.dumps(catalog))
    index = TekAFGFamily.index_path().read_text()
    path.with_name("acme.index.json").write_text(index)
    return path


def use_acme(tmp_path, monkeypatch, cls, recorded=None):
    """Load ``cls`` beside the drivers that Beamfind has."""
    tmp_path.mkdir(exist_ok=True)
    if recorded is None:
        recorded = bool(cls.models[0].bench_checked)
    catalog = write_catalog(tmp_path, recorded)
    monkeypatch.setattr(Acme, "catalog_path", classmethod(lambda cls: catalog))
    drivers = load_drivers(None) | {"acme": cls}
    for module in (app_module, setup_tools):
        monkeypatch.setattr(module, "load_drivers", lambda drivers_dir: drivers)


@asynccontextmanager
async def acme_bench(tmp_path, monkeypatch, *, cls=Acme, line=True, recorded=None):
    """The service with one Acme in its bench file, simulated, and a client. ``line`` is
    whether its entry says that the user accepts the manual's commands."""
    use_acme(tmp_path, monkeypatch, cls, recorded)
    clock = FakeClock()
    sim = SimAcme(clock=clock.monotonic, firmware=FIRMWARE)
    sim.errors.clear()  # it's been on a while
    tap = DeviceTap(sim)
    given = "unconfirmed = true\n" if line else ""
    path = write_bench(tmp_path, ENTRY.format(line=given))
    app = daemon.build_app(
        path,
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"acme": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, /, **arguments):
            result = await client.call_tool(name, arguments)
            await settle(app)
            return result

        yield SimpleNamespace(
            app=app,
            worker=app.workers["acme"],
            state=app.workers["acme"].state,
            driver=app.drivers["acme"],
            catalog=app.catalogs["acme"],
            sim=sim,
            tap=tap,
            clock=clock,
            session=session,
            client=client,
            call=call,
        )
        # Leave no timer to the service's stop.
        tap.drop = tap.before = tap.rewrite = None
        sim.gone, sim.clear_helps = False, True
        await call("bench_safe")
