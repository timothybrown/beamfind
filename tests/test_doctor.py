"""``beamfind doctor`` and ``beamfind udev-rule``, on a made-up computer (``Machine``).

Nothing here reads this computer's own /sys, /dev, /lib/modules or udev rules, and no
command is run: what systemctl, loginctl and claude say is made up too.
"""

import builtins
import errno
import grp
import json
import os
import pwd
import re
import shlex
import subprocess
import threading
from fnmatch import fnmatchcase
from pathlib import Path

import anyio
import pytest

from beamfind import cli, daemon, doctor, setup_tools
from beamfind.instruments.hp3488a import HP3488A
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.instruments.keysight33220a import Keysight33220A
from beamfind.instruments.keysight34461a import Keysight34461A
from beamfind.instruments.keysight_infiniivision import KeysightInfiniiVision
from beamfind.instruments.rigol_dg800 import RigolDG800
from beamfind.instruments.rigol_dg1000z import RigolDG1000Z
from beamfind.instruments.rigol_dho800 import RigolDHO800
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.instruments.rigol_ds1000z import RigolDS1000Z
from beamfind.instruments.rigol_mho900 import RigolMHO900
from beamfind.instruments.rigol_mso5000 import RigolMSO5000
from beamfind.instruments.siglent_sdg import SiglentSDG
from beamfind.instruments.siglent_sdm import SiglentSDM
from beamfind.instruments.siglent_sds import SiglentSDS
from beamfind.instruments.siglent_sds1000xe import SiglentSDS1000XE
from beamfind.instruments.siglent_spd import SiglentSPD
from beamfind.instruments.siglent_spd1000x import SiglentSPD1000X
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.instruments.tek_afg3000 import TekAFG3000
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.instruments.tek_tds2000 import TekTDS2000
from tests.test_app_swap import from_file, write_bench
from tests.test_daemon import serving
from tests.test_server import settle
from tests.transports.test_discovery import FakeTtys

FIXTURES = Path(__file__).parent / "fixtures"
GROUPS = {"root": 0, "dialout": 20, "testgear": 990, "you": 1000}
SCOPE = {"vid": "0699", "pid": "03a4", "serial": "C000101", "product": "MSO2024B"}
DROP_IN = """\
from beamfind.instruments.keithley2230 import Keithley2230


class Private(Keithley2230):
    model = "private"
    vid = "1AB1"
"""


class Machine(FakeTtys):
    """A computer's sysfs, /dev, kernel modules, udev rules, accounts and groups. The
    process is the service: it has ``groups``, and the group database gives the account
    ``database``. ``owned`` says who may use a file."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path / "sys")
        self.home, self.rules = tmp_path / "my home", tmp_path / "rules.d"
        self.drivers = self.home / ".config" / "beamfind" / "instruments"
        self.modules = tmp_path / "modules" / os.uname().release
        self.share = self.home / ".local" / "share" / "beamfind"
        for folder in (self.dev, self.rules, self.drivers, self.modules, self.share):
            folder.mkdir(parents=True)
        self.account, self.uid = "you", 1000
        self.groups, self.database = {"you"}, {"you"}
        self.known = dict(GROUPS)
        self.owned: dict[str, tuple[int, str, int]] = {}
        self.login: set[str] = set()  # nodes a desktop login's access list opens
        self.says = {"loginctl": "yes", "claude": "2.1.346 (Claude Code)"}
        self.systemctl = {"is-enabled": "enabled", "is-active": "active"}
        self.answer = None  # the service's, or what cli.control raises
        self.empty = False  # no instrument in the bench file
        self.off_path = False  # claude is only in ~/.local/bin
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setattr(doctor, "SYSFS", self.root)
        monkeypatch.setattr(doctor, "RULES_DIR", self.rules)
        monkeypatch.setattr(doctor, "MODULES", self.modules.parent)
        monkeypatch.setattr(setup_tools, "DEV_ROOT", self.dev)
        monkeypatch.setattr(cli, "_systemctl_query", self._systemctl)
        monkeypatch.setattr(doctor, "_output", lambda *c: self.says[Path(c[0]).name])
        monkeypatch.setattr(
            doctor.shutil,
            "which",
            lambda c: (
                str(c)
                if self.says["claude"] and not (self.off_path and c == "claude")
                else None
            ),
        )
        self._real_stat, self._real_access = os.stat, os.access
        for name in ("getuid", "geteuid"):
            monkeypatch.setattr(os, name, lambda: self.uid)
        monkeypatch.setattr(os, "getegid", lambda: GROUPS["you"])
        monkeypatch.setattr(os, "getgroups", lambda: self._ids(self.groups))
        monkeypatch.setattr(os, "getgrouplist", lambda *_: self._ids(self.database))
        monkeypatch.setattr(os, "stat", self._stat)
        monkeypatch.setattr(os, "access", self._access)
        monkeypatch.setattr(pwd, "getpwuid", self._user)
        monkeypatch.setattr(grp, "getgrnam", lambda n: self._group(n, self.known[n]))
        names = {gid: name for name, gid in GROUPS.items()}
        monkeypatch.setattr(grp, "getgrgid", lambda g: self._group(names[g], g))

    def _ids(self, names):
        return [GROUPS[name] for name in names]

    def _group(self, name, gid):
        return grp.struct_group((name, "x", gid, []))

    def _user(self, uid):
        return pwd.struct_passwd((self.account, "x", uid, 1000, "", "/", "/bin/sh"))

    def _stat(self, path, **options):
        found = self._real_stat(path, **options)
        if self.owned and not isinstance(path, int):
            owned = self.owned.get(os.path.realpath(path))
            if owned:
                uid, group, mode = owned
                return os.stat_result(
                    (mode, *found[1:4], uid, GROUPS[group], *found[6:])
                )
        return found

    def _access(self, path, mode):
        owned = self.owned.get(os.path.realpath(path))
        if owned is None:
            return self._real_access(path, mode)
        if Path(path).name in self.login:
            return True
        uid, group, bits = owned
        shift = 6 if uid == self.uid else 3 if group in self.groups else 0
        return (bits >> shift) & mode == mode

    def _systemctl(self, verb, *units):
        said = self.systemctl[verb]
        code = 0 if said in ("enabled", "active") else 1
        return subprocess.CompletedProcess((), code, f"{said}\n", "")

    def own(self, path, group, mode=0o660, uid=0):
        path.touch()
        self.owned[os.path.realpath(path)] = (uid, group, mode)

    def supply(self, group="root", mode=0o600, **ids):
        self.add(0, "3-2.2", **ids)
        self.own(self.dev / "usbtmc0", group, mode)

    def scope(self, group="testgear", reset="testgear"):
        self.add(1, "3-2.3", **SCOPE)
        self.own(self.dev / "usbtmc1", group)
        self.own(self.bus_devices / "3-2.3" / "authorized", reset, 0o664)

    def no_node(self, **lists):
        """The supply is on the bus with no usbtmc node; what the kernel's module lists
        say, or no lists at all."""
        self.supply()
        self.remove_node(0, "3-2.2")
        for name, line in lists.items():
            (self.modules / f"modules.{name}").write_text(f"{line}\n")

    def cable(self, name="ttyUSB0", serial="A1B2C3D4", usb_path="3-2.4", mode=0o660):
        self.add_cable(name, usb_path, serial=serial)
        self.own(self.dev / name, "dialout", mode)

    def second_cable(self, **how):
        """The other meter's."""
        self.cable("ttyUSB1", "SECOND", "3-2.5", **how)

    def join(self, *groups, service=True):
        self.database |= set(groups)
        if service:
            self.groups |= set(groups)

    def another_account(self):
        (self.rules / "70-beamfind-bob.rules").touch()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return Machine(tmp_path, monkeypatch)


@pytest.fixture
def app(tmp_path, machine):
    """The tests' bench, a supply and two meters on cables, with this machine's sysfs."""
    supply, meter = ((FIXTURES / f"{x}.toml").read_text() for x in ("bench", "meter"))
    second = meter.replace("units.meter", "units.second").replace("A1B2C3D4", "SECOND")
    second = second.replace("1234567", "7654321")
    bench = f"{supply}{meter}\n{second}"
    app = from_file(write_bench(tmp_path, bench))
    app.scan_root = machine.root
    return app


def run(capsys, *argv):
    code = cli.main([str(arg) for arg in argv])
    return code, *capsys.readouterr()


NO_MODEM = ', ENV{ID_MM_PORT_IGNORE}="1"'


def cable_line(match, account=1000):
    return (
        'ACTION=="add|change", SUBSYSTEM=="tty", KERNEL=="ttyUSB*|ttyACM*",'
        ' ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001",'
        f' {match}, RUN+="/bin/chown {account} $env{{DEVNAME}}"{NO_MODEM}'
    )


HOSTILE = 'A1", RUN+="/x $%\\'


@pytest.mark.parametrize(
    ("group", "serial", "match"),
    [
        ("testgear", None, None),
        (None, "B1.c_2-3", 'ATTRS{serial}=="B1.c_2-3"'),
        (None, None, 'KERNELS=="3-2.4"'),
        (None, HOSTILE, 'ATTRS{serial}=="A1*RUN*x*"'),
        (None, '"*"', 'KERNELS=="3-2.4"'),  # nothing of it is left to match by
    ],
)
def test_the_rule_covers_every_drivers_ids_and_only_the_named_cables(
    machine, capsys, group, serial, match
):
    """Each line once, and none for anything else. An earlier cable's line stays, if
    it's just as Beamfind writes it, or wrote it before it kept ModemManager away."""
    (machine.drivers / "private.py").write_text(DROP_IN)
    machine.cable("ttyUSB0", serial=serial)
    machine.cable("ttyUSB1", serial="OTHER", usb_path="3-2.5")
    earlier = cable_line('ATTRS{serial}=="EARLIER"')
    loose = [
        cable_line('ATTRS{serial}=="*"'),
        cable_line('ATTRS{serial}=="E1"', 1001),
        cable_line('ATTRS{serial}=="E2"') + ', RUN+="/x"',
        cable_line('ATTRS{serial}=="E3", RUN+="/x"'),
    ]
    machine.account = "carol@example.com"
    file = machine.rules / "70-beamfind-carol@example.com.rules"
    file.write_text("\n".join([*loose, earlier.removesuffix(NO_MODEM), ""]))
    form = ["--group", group] if group else ["--cable", "/dev/ttyUSB0"]
    code, out, _ = run(capsys, "udev-rule", *form)
    assert code == 0
    node = 'RUN+="/bin/chown 1000 $env{DEVNAME}"'
    reset = 'RUN+="/bin/chown 1000 /sys%p/authorized"'
    if group:
        node = 'GROUP="testgear", MODE="0660"'
        reset = (
            'RUN+="/bin/chgrp testgear /sys%p/authorized",'
            ' RUN+="/bin/chmod g+w /sys%p/authorized"'
        )
    expected = [] if group else [earlier, cable_line(match)]
    families = (
        Keithley2230,
        Keysight34461A,
        RigolDP800,
        RigolDS1000Z,
        RigolDG1000Z,
        RigolDG800,
        Keysight33220A,
        RigolDHO800,
        RigolMHO900,
        RigolMSO5000,
        SiglentSDG,
        SiglentSDM,
        SiglentSDS,
        SiglentSDS1000XE,
        SiglentSPD,
        SiglentSPD1000X,
        TekAFGFamily,
        TekAFG3000,
        TekMSO2000Family,
        TekTDS2000,
    )
    known = [(cls.vid, pid, cls) for cls in families for pid in cls.pids()]
    known += [("1ab1", pid, Keithley2230) for pid in Keithley2230.pids()]
    known += [("0483", "7540", SiglentSPD)]  # its second pair
    known += [("f4ec", pid, SiglentSDM) for pid in ("1201", "1206")]
    known += [
        (*ids.split(":"), KeysightInfiniiVision)
        for ids in KeysightInfiniiVision.other_ids
    ]
    known += [("03eb", "2065", HP3488A)]  # a UsbGpib
    for vid, pid, cls in known:
        ids = f'ATTRS{{idVendor}}=="{vid}", ATTRS{{idProduct}}=="{pid}"'
        start = 'ACTION=="add|change", SUBSYSTEM=="usb'
        line = f'{start}misc", KERNEL=="usbtmc*", {ids}, {node}'
        expected += [line] * (line not in expected)  # two drivers can share an ID
        if cls is TekMSO2000Family:
            device = f'{start}", ENV{{DEVTYPE}}=="usb_device", '
            expected.append(f"{device}{ids.replace('ATTRS', 'ATTR')}, {reset}")
    lines = [line for line in out.splitlines() if not line.startswith("#")]
    assert sorted(lines) == sorted(expected)
    if match and "serial" in match:  # it still finds the cable
        assert fnmatchcase(serial, re.search(r'=="(.*)"', match)[1])


@pytest.mark.parametrize(
    ("change", "options", "says"),
    [
        ({"others": True}, [], "--group testgear"),
        ({"account": "a b"}, [], "--group testgear"),
        ({"account": 'a"b'}, [], "--group testgear"),
        ({"account": "-x"}, [], "--group testgear"),
        ({"uid": 0}, [], "Nothing was changed"),
        ({"uid": 0}, ["--group", "testgear"], "Nothing was changed"),
        ({}, ["--group", "nosuch"], "sudo groupadd --system nosuch"),
        ({}, ["--group", "a b"], "can't go into a udev rule"),
        ({}, ["--group", "testgear", "--cable", "ttyUSB0"], "dialout"),
        ({}, ["--cable", "ttyUSB7"], "isn't a USB-serial cable"),
        ({}, ["--cable", "ttyUSB0/../ttyUSB0"], "isn't a USB-serial cable"),
        ({"full": True}, [], "wasn't written"),
        ({"theirs": True}, [], "Don't install it"),
    ],
)
def test_a_refusal_or_a_failed_write_leaves_no_rule_to_install(
    machine, capsys, monkeypatch, change, options, says
):
    """Another account's file doesn't stop the group form. Run as root, it changes
    nothing."""
    out = machine.share / "new.rules"
    machine.cable()
    assert run(capsys, "udev-rule", "--out", out)[0] == 0
    assert out.read_text().startswith("# Beamfind's udev rule for the account you")
    machine.account = change.get("account", "you")
    machine.uid = change.get("uid", 1000)
    if "others" in change:
        machine.another_account()
        group = ["--group", "testgear"]
        assert run(capsys, "udev-rule", "--out", out, *group)[0] == 0
    if "full" in change:

        def full(fd):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "fsync", full)
    if "theirs" in change:
        out.write_text("my notes")
    before = out.read_text()
    code, printed, error = run(capsys, "udev-rule", "--out", out, *options)
    assert code != 0 and not printed
    assert says in error
    left = {file.name: file.read_text() for file in machine.share.iterdir()}
    kept = "theirs" in change or machine.uid == 0
    assert left == ({"new.rules": before} if kept else {})


MODPROBE = "sudo modprobe usbtmc"
MODULE = "kernel/drivers/usb/class/usbtmc.ko"


def shared(m):
    """An install with the group ``testgear`` and the serial port's own group."""
    m.join("testgear", "dialout")
    m.supply("testgear", 0o660)
    m.scope()
    m.cable()


def chain(form, file):
    return (
        f"BIN udev-rule {form}--out SHARE/{file} && sudo install -m 0644 SHARE/{file}"
        " RULES/ && sudo udevadm control --reload && sudo udevadm trigger --settle"
    )


MINE = "70-beamfind-you.rules"
JOIN = "sudo usermod -aG"
ADD = "claude mcp add --scope user beamfind --"
START = "Then start Claude Code with this line, and type: /mcp__beamfind__setup"
AWAY = [
    "lab-host, use the name",
    "run `ssh-copy-id lab-host`",
    "ssh -o BatchMode=yes lab-host .local/bin/beamfind s",
]
OVER_SSH = (
    "ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host"
    " .local/bin/beamfind-bridge"
)
GAPS = {
    # what is so, the exit code, what doctor says and what it doesn't
    "testgear": (
        shared,
        0,
        [
            "through the group testgear",
            "It can reset",
            "Claude Code 2.1.346",
            "isn't listed is switched off",
        ],
        ["udev-rule", "mcp add"],
    ),
    "an empty bench file": (
        lambda m: (setattr(m, "empty", True), m.supply(mode=0o666)),
        0,
        [f"{ADD} BRIDGE Or connect", *AWAY, f"{ADD} {OVER_SSH} {START} claude"],
        ["udev-rule"],
    ),
    "an empty bench file, and claude off PATH": (
        lambda m: (setattr(m, "empty", True), setattr(m, "off_path", True)),
        0,
        [f"CLAUDE {ADD[7:]} BRIDGE", f"{ADD} {OVER_SSH} {START} CLAUDE"],
        [],
    ),
    "an empty bench file, and Claude Code elsewhere": (
        lambda m: (setattr(m, "empty", True), m.says.update(claude=None)),
        *(0, ["from the computer it's on", *AWAY, f"{ADD} {OVER_SSH}"], ["BRIDGE"]),
    ),
    "an empty bench file, and something to fix": (
        lambda m: (setattr(m, "empty", True), m.supply()),
        *(1, [chain("", MINE)], ["mcp add"]),
    ),
    "a cable for the bench": (
        lambda m: (m.supply(), m.scope(), m.cable()),
        1,
        ["group dialout has it now", chain("--cable ttyUSB0 ", MINE)],
        [chain("", MINE), "Reboot", JOIN],
    ),
    "no reset": (
        lambda m: (m.join("testgear"), m.scope(reset="root")),
        1,
        ["can't reset its USB link", chain("", MINE)],
        ["Reboot", "--cable"],
    ),
    "a USB node gone": (
        lambda m: (m.supply(), (m.dev / "usbtmc0").unlink()),
        *(1, ["USB: the service can't find", "plug it in again"], ["sudo"]),
    ),
    "a port gone": (
        lambda m: (m.cable(), (m.dev / "ttyUSB0").unlink()),
        *(1, ["Serial: the service can't find", "plug it in again"], ["sudo"]),
    ),
    "two cables": (
        lambda m: (m.cable(), m.second_cable()),
        *(1, [chain("--cable ttyUSB0 --cable ttyUSB1 ", MINE)], ["Reboot"]),
    ),
    "a cable's group joined later": (
        lambda m: (m.join("dialout", service=False), m.cable()),
        *(1, ["in the group dialout", "Reboot"], ["sudo"]),
    ),
    "a reset file's group joined later": (
        lambda m: (
            *(m.join("dialout"), m.join("testgear", service=False)),
            m.scope(group="dialout"),
        ),
        *(1, ["can't reset", "in the group testgear", "Reboot"], ["sudo"]),
    ),
    "a desktop login": (  # the second cable's port is open to everyone
        lambda m: (
            *(m.login.update(("usbtmc0", "ttyUSB0")), m.supply(mode=0o660)),
            *(m.cable(), m.second_cable(mode=0o666)),
        ),
        1,
        [
            "usbtmc0 only through a desktop login",
            "(`meter` in the bench file) only through a desktop login",
            "ok Serial: the service can open",
            chain("--cable ttyUSB0 ", MINE),
        ],
        ["Reboot"],
    ),
    "joined later": (
        lambda m: (m.join("testgear", service=False), m.supply("testgear", 0o660)),
        1,
        ["in the group testgear", "Reboot"],
        ["sudo"],
    ),
    "another account": (
        lambda m: (m.another_account(), m.supply(), m.cable(), m.known.pop("testgear")),
        1,
        [
            "sudo groupadd --system testgear",
            f"{JOIN} testgear you",
            chain("--group testgear ", "70-beamfind.rules"),
            f"{JOIN} dialout you",
            "reboot",
        ],
        ["--cable", MINE],
    ),
    "a cable of another kind": (
        lambda m: m.cable(serial="OTHER"),
        0,
        [
            "may be anything",
            chain("--cable ttyUSB0 ", MINE),
            "isn't listed is switched off",
        ],
        ["Serial:"],
    ),
    "not loaded": (lambda m: m.no_node(dep=f"{MODULE}.zst: a.ko"), 1, [MODPROBE], []),
    "no such module": (
        lambda m: m.no_node(dep="kernel/a.ko: kernel/notusbtmc.ko", builtin="b.ko"),
        *(1, ["has no usbtmc module", "linux-modules-extra-"], ["sudo", "Reboot"]),
    ),
    "an updated kernel": (
        lambda m: (m.no_node(), m.modules.rmdir()),
        *(1, ["Reboot"], ["sudo"]),
    ),
    "built in": (
        lambda m: m.no_node(dep="", builtin=MODULE),
        *(1, ["plug it in again"], ["sudo"]),
    ),
    "found": (lambda m: m.supply(serial="7654321"), 1, ["Found, not set up: "], []),
    "no linger": (
        lambda m: m.says.update(loginctl="no"),
        *(1, ["loginctl enable-linger"], ["sudo"]),
    ),
    "no Claude Code": (
        lambda m: m.says.update(claude=None),
        *(0, ["isn't on this computer. That's fine"], ["2.1.346"]),
    ),
    "an old Claude Code": (
        lambda m: m.says.update(claude="2.1.99 (Claude Code)"),
        *(1, ["2.1.246 or newer", "claude update"], ["ok Claude Code"]),
    ),
    "a failing service": (
        lambda m: setattr(m, "answer", cli.NoAnswer("no answer")),
        *(1, ["journalctl --user -u beamfind.service"], ["enable --now"]),
    ),
    "a service that can't start": (
        lambda m: (
            setattr(m, "answer", cli.NoAnswer("nothing is listening")),
            m.systemctl.update({"is-active": "failed"}),
        ),
        *(1, ["journalctl", "reset-failed", "start beamfind.socket"], ["enable"]),
    ),
    "a service not enabled": (
        lambda m: (
            setattr(m, "answer", cli.NoAnswer("no socket")),
            m.systemctl.update({"is-enabled": "disabled"}),
        ),
        *(1, ["systemctl --user enable --now beamfind.socket"], ["journalctl"]),
    ),
}


@pytest.mark.parametrize("case", GAPS)
def test_each_gap_gives_its_fix(machine, app, capsys, monkeypatch, case):
    """An ordinary install with ``testgear`` has none."""
    so, wanted, says, not_said = GAPS[case]
    so(machine)
    if machine.empty:
        app.config = app.config.model_copy(update={"units": {}})

    def control(path, op, timeout):
        if machine.answer is not None:
            raise machine.answer
        return json.loads(json.dumps(doctor.access(app)))

    monkeypatch.setattr(cli, "control", control)
    code, out, error = run(capsys, "doctor", "--socket", "/nowhere")
    assert not error
    names = {
        machine.home / ".local/bin/beamfind": "BIN",
        machine.home / ".local/bin/beamfind-bridge": "BRIDGE",
        machine.home / ".local/bin/claude": "CLAUDE",
        machine.share / MINE: f"SHARE/{MINE}",
        machine.share / "70-beamfind.rules": "SHARE/70-beamfind.rules",
        machine.rules: "RULES",
    }
    for path, short in names.items():  # as a shell needs them: the home has a space
        out = out.replace(shlex.quote(str(path)), short)
    out = " ".join(out.replace("\\\n", " ").split())
    assert [text for text in says if text not in out] == [], out
    assert [text for text in not_said if text in out] == [], out
    assert code == wanted
    assert ("Then run: BIN doctor" in out) is bool(wanted)


@pytest.mark.anyio
async def test_the_answer_is_the_services_own(
    machine, app, capsys, monkeypatch, short_socket_path
):
    """The service answers while it drains, in a thread, by the groups it started with,
    whatever the shell's are. It opens no node. One too old needs a restart."""
    machine.join("testgear", service=False)
    machine.supply("testgear", 0o660)
    real, real_access, opened, threads = cli.control, doctor.access, [], []

    def access(app):
        threads.append(threading.current_thread())
        return real_access(app)

    def asked(*args):
        answer = real(*args)
        machine.join("testgear")  # the shell's session is newer
        return answer

    def watched(opener):
        def watch(file, *args, **kwargs):
            opened.append(str(file))
            return opener(file, *args, **kwargs)

        return watch

    monkeypatch.setattr(doctor, "access", access)
    monkeypatch.setattr(cli, "control", asked)
    monkeypatch.setattr(builtins, "open", watched(builtins.open))
    monkeypatch.setattr(os, "open", watched(os.open))
    async with serving(app, short_socket_path):
        await settle(app)
        app.draining = True
        argv = ["doctor", "--socket", str(short_socket_path)]
        code = await anyio.to_thread.run_sync(cli.main, argv)
        out = " ".join(capsys.readouterr().out.split())
        app.draining = False
        monkeypatch.setattr(daemon, "ACCESS", "not yet")
        await anyio.to_thread.run_sync(cli.main, argv)
        older = capsys.readouterr().out
    assert code == 1 and "the service started before that. Reboot." in out
    assert f"{machine.home}/.local/bin/beamfind' restart\n" in older
    # Not on the event loop, where a slow read would hold up a turn-off.
    assert threads and threading.current_thread() not in threads
    assert not [name for name in opened if name.startswith(str(machine.dev))]
