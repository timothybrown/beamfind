"""``beamfind doctor`` and ``beamfind udev-rule``: whether the service can open what's
plugged in, and the udev rule that lets it.

- **``access``** is the service's part of the check, for its control request of that
  name. The service may have an older session's groups, so what the user's shell can open
  proves nothing. It finds instruments with bench_scan's own code, reads sysfs and stats
  nodes. It opens none and sends nothing.
- **``access_lines``** and **``host_lines``** are the shell's part: a line for each thing
  checked, "ok" or "fix", and what to paste for a fix. Beamfind prints ``sudo`` lines and
  never runs them.
- **``write_rule``** makes the rule. The account form runs ``chown`` on the ``usbtmc``
  node of every USB ID that a loaded driver claims, on the scopes' ``authorized`` files
  and on the serial cables the user named. ``chown`` because the rule then works at once,
  also for sysfs files, and systemd is dropping ``OWNER=`` for ordinary accounts. The
  group form is for a computer that several accounts share.

**Root runs what the rule says,** and its values come from the password database, from
drivers and from devices. So each one is checked where it's put into a line (``_checked``),
and a cable's serial number is reduced to a pattern of safe characters.
"""

import grp
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from beamfind import setup_tools
from beamfind.instruments.base import Driver
from beamfind.instruments.loader import load_drivers
from beamfind.setup_tools import (
    _claimed_by,
    _node_access,
    _printable,
    _scanned_serial_ports,
    _usb_name,
    found_not_set_up,
)
from beamfind.transports.discovery import (
    USBGPIB_IDS,
    ScannedNode,
    _scan_attributes,
    _usb_device_above,
    list_usbtmc,
)
from beamfind.transports.open import kinds_of

if TYPE_CHECKING:
    from beamfind.app import App

SYSFS = Path("/sys")
MODULES = Path("/lib/modules")
RULES_DIR = Path("/etc/udev/rules.d")
# The group form's file, and the group the guide shares instruments through.
SHARED_FILE = "70-beamfind.rules"
SHARED_GROUP = "testgear"
# The oldest Claude Code whose approval prompts we know hold.
OLDEST = "2.1.246"
# How long loginctl or claude may take to answer.
QUICK_S = 10.0


class Refused(Exception):
    """The rule can't be made or written; the message says why."""


# The rule

# An account's name goes into its file's name and comment. A directory service's may be
# like an email address.
_ACCOUNT = re.compile(r"[A-Za-z0-9_.@][A-Za-z0-9_.@-]*")
# A group's name goes to chgrp, which mustn't read it as an option.
_GROUP = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
_USB_ID = re.compile(r"[0-9a-f]{4}")
_USB_PORT = re.compile(r"[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*)*")
_SERIAL = re.compile(r"[A-Za-z0-9_.*-]*[A-Za-z0-9][A-Za-z0-9_.*-]*")
_TTY = re.compile(r"(?:/dev/)?(tty(?:USB|ACM)[0-9]+)")

_NODE = 'ACTION=="add|change", SUBSYSTEM=="usbmisc", KERNEL=="usbtmc*", '
_DEVICE = 'ACTION=="add|change", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
_CABLE = 'ACTION=="add|change", SUBSYSTEM=="tty", KERNEL=="ttyUSB*|ttyACM*", '
# ModemManager would ask a new port whether it's a modem, and an AR488 passes that on.
_NO_MODEM = ', ENV{ID_MM_PORT_IGNORE}="1"'

# Every rule file starts with this, and --out replaces no other file.
_MARK = "# Beamfind's udev rule"
_ACCOUNT_COMMENT = (
    _MARK
    + """ for the account {account}, written by `beamfind udev-rule`.
#
# It makes {account}, account number {uid}, the owner of each USB instrument that
# Beamfind's drivers know, and of a scope's "authorized" file, through which Beamfind
# resets the scope's USB link. Groups and modes stay as they are. It belongs in
# {file}.
#
# A line with SUBSYSTEM=="tty" is for one serial cable, named with --cable. A new file
# keeps the ones in the installed file. To drop one, delete its line there, run
# `sudo udevadm control --reload`, then unplug the cable and plug it in again.
"""
)
_GROUP_COMMENT = (
    _MARK
    + """ for the group {group}, written by `beamfind udev-rule --group`.
#
# It gives {group} each USB instrument that Beamfind's drivers know, and a scope's
# "authorized" file, through which Beamfind resets the scope's USB link. It belongs in
# {file}. Serial cables keep the distribution's own group.
"""
)


def _checked(pattern: re.Pattern[str], value: str, what: str) -> str:
    """``value``, if it may go into a rule that root runs."""
    if not pattern.fullmatch(value):
        raise Refused(f"{what} {value!r} can't go into a udev rule")
    return value


@dataclass(frozen=True)
class _Cable:
    """A serial cable, as its rule matches it: by its USB IDs, and its serial number's
    pattern or the USB port it's in. The IDs alone would cover every cable of its kind."""

    vid: str
    pid: str
    serial: str | None
    port: str | None

    def line(self) -> str:
        match = _ids("ATTRS", self.vid, self.pid)
        if self.serial is not None:
            serial = _checked(_SERIAL, self.serial, "the USB serial number")
            match += f', ATTRS{{serial}}=="{serial}"'
        else:
            port = _checked(_USB_PORT, self.port or "", "the USB port")
            match += f', KERNELS=="{port}"'
        return f"{_CABLE}{match}, {_chown()}{_NO_MODEM}"


def _ids(key: str, vid: str, pid: str) -> str:
    vid = _checked(_USB_ID, vid, "the USB vendor ID")
    pid = _checked(_USB_ID, pid, "the USB product ID")
    return f'{key}{{idVendor}}=="{vid}", {key}{{idProduct}}=="{pid}"'


def _chown(what: str = "$env{DEVNAME}") -> str:
    """Names this account by its number. At boot, udev runs this before a directory
    service such as sssd can look up a name."""
    return f'RUN+="/bin/chown {os.getuid():d} {what}"'


def write_rule(
    drivers_dir: Path, out: Path | None, cables: Sequence[str], group: str | None
) -> None:
    """Print the rule, or write it to ``out``. Refused if it can't, and then nothing at
    ``out`` is a rule to install: an earlier one is removed first. Only a run as root
    changes nothing, since ``out`` may then be the installed rule."""
    if 0 in (os.getuid(), os.geteuid()):
        raise Refused(
            "run this as the account Beamfind runs as, without sudo: the rule is for"
            " that account, and only its installation needs sudo. Nothing was changed"
        )
    if out is not None:
        _remove_earlier(out)
    if group is not None:
        text = _group_rule(drivers_dir, cables, group)
    else:
        text = _account_rule(drivers_dir, cables)
    if out is not None:
        _write(out, text)
        return
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except OSError as e:
        raise Refused(f"couldn't print the whole rule: {e.strerror}") from e


def _account_rule(drivers_dir: Path, cables: Sequence[str]) -> str:
    try:
        account = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        raise Refused("this account has no name in the password database") from None
    if not _ACCOUNT.fullmatch(account):
        raise Refused(
            f"the account name {account!r} can't go into a udev rule. Give the"
            f" instruments to a group instead: `beamfind udev-rule --group {SHARED_GROUP}`"
        )
    installed = RULES_DIR / _account_file(account)
    if others := _other_accounts(account):
        raise Refused(
            f"{RULES_DIR / others[0]} gives the instruments to another account, and this"
            " rule would take them away from it. To share them, give them to a group:"
            f" `beamfind udev-rule --group {SHARED_GROUP}`. guide/install.md, in the"
            " beamfind folder, has all the lines for that"
        )
    lines = []
    for (vid, pid), reset in _claims(drivers_dir).items():
        lines.append(f"{_NODE}{_ids('ATTRS', vid, pid)}, {_chown()}")
        if reset:
            chown = _chown("/sys%p/authorized")
            lines.append(f"{_DEVICE}{_ids('ATTR', vid, pid)}, {chown}")
    lines += _named_earlier(installed)
    lines += [_plugged_in(name).line() for name in cables]
    comment = _ACCOUNT_COMMENT.format(account=account, uid=os.getuid(), file=installed)
    return comment + "".join(f"{line}\n" for line in dict.fromkeys(lines))


def _group_rule(drivers_dir: Path, cables: Sequence[str], group: str) -> str:
    if cables:
        raise Refused(
            "--cable can't go with --group: a port has one group, and it stays the"
            " distribution's, often dialout, or uucp on Arch. Add each account to that"
            " one instead. `ls -l` on the port shows its group"
        )
    _checked(_GROUP, group, "the group name")
    try:
        grp.getgrnam(group)
    except KeyError:
        raise Refused(
            f"there's no group {group}. These lines create it and add your account:\n"
            f"  sudo groupadd --system {group}\n"
            f'  sudo usermod -aG {group} "$USER"\n'
            "Then run this again. Beamfind gets the group when you reboot"
        ) from None
    lines = []
    for (vid, pid), reset in _claims(drivers_dir).items():
        ids = _ids("ATTRS", vid, pid)
        lines.append(f'{_NODE}{ids}, GROUP="{group}", MODE="0660"')
        if reset:
            lines.append(
                f"{_DEVICE}{_ids('ATTR', vid, pid)},"
                f' RUN+="/bin/chgrp {group} /sys%p/authorized",'
                ' RUN+="/bin/chmod g+w /sys%p/authorized"'
            )
    comment = _GROUP_COMMENT.format(group=group, file=RULES_DIR / SHARED_FILE)
    return comment + "".join(f"{line}\n" for line in lines)


def _claims(drivers_dir: Path) -> dict[tuple[str, str], bool]:
    """The USB IDs that the loaded drivers claim, each once, and whether Beamfind may
    reset that device's USB link."""
    claims: dict[tuple[str, str], bool] = {}
    for cls in dict.fromkeys(load_drivers(drivers_dir).values()):
        for pair in cls.usb_ids():
            vid, _, pid = pair.partition(":")
            ids = (vid, pid)
            claims[ids] = claims.get(ids, False) or cls.reauthorize_on_quarantine
        if "usbgpib" in kinds_of(cls):
            claims.setdefault(USBGPIB_IDS, False)
    return claims


def _account_file(account: str) -> str:
    return f"70-beamfind-{account}.rules"


def _other_accounts(account: str) -> list[str]:
    """The installed rule files of other accounts."""
    try:
        names = sorted(os.listdir(RULES_DIR))
    except FileNotFoundError:
        return []
    except OSError as e:
        raise Refused(f"couldn't read {RULES_DIR}: {e.strerror}") from e
    return [
        name
        for name in names
        if name.startswith("70-beamfind-")
        and name.endswith(".rules")
        and name != _account_file(account)
    ]


_CABLE_LINE = re.compile(
    re.escape(_CABLE)
    + r'ATTRS\{idVendor\}=="(?P<vid>[^"]*)", ATTRS\{idProduct\}=="(?P<pid>[^"]*)", '
    r'(?:ATTRS\{serial\}=="(?P<serial>[^"]*)"|KERNELS=="(?P<port>[^"]*)"), RUN.*'
)


def _named_earlier(installed: Path) -> list[str]:
    """The cable lines in the account's installed file, which the new one replaces. Only
    a line that Beamfind would write itself, letter for letter, is kept."""
    try:
        text = installed.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as e:
        raise Refused(
            f"couldn't read {installed} for the cables it covers: {e.strerror}"
        ) from e
    kept = []
    for line in text.split("\n"):
        if found := _CABLE_LINE.fullmatch(line):
            with suppress(Refused):
                ours = _Cable(**found.groupdict()).line()
                if line in (ours, ours.removesuffix(_NO_MODEM)):  # one from before too
                    kept.append(ours)
    return kept


def _plugged_in(name: str) -> _Cable:
    """The USB-serial cable at ``ttyUSB0``, ``ttyACM0`` or the like."""
    found = _TTY.fullmatch(name)
    device = None
    if found:
        device = _usb_device_above(SYSFS / "class" / "tty" / found[1] / "device")
    if device is None:
        raise Refused(
            f"{name!r} isn't a USB-serial cable that's plugged in. Name its port, such"
            " as ttyUSB0"
        )
    try:
        vid, pid = ((device / f"id{x}").read_text() for x in ("Vendor", "Product"))
    except (OSError, UnicodeError) as e:
        raise Refused(f"couldn't read the USB details of {name}") from e
    try:
        # As udev compares it: whole, but for the line's end.
        serial = (device / "serial").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        serial = ""
    except OSError as e:
        raise Refused(f"couldn't read the USB details of {name}") from e
    # A device chooses its own serial number. "*" stands for any text in a udev rule.
    pattern = re.sub(r"[^A-Za-z0-9_.-]+", "*", serial.rstrip("\n"))
    usable = _SERIAL.fullmatch(pattern)
    return _Cable(
        vid.strip().lower(),
        pid.strip().lower(),
        serial=pattern if usable else None,
        port=None if usable else device.name,
    )


def _remove_earlier(out: Path) -> None:
    """Remove a rule written to ``out`` before, so that a refusal leaves none there."""
    left = f"{out} is still there. Don't install it"
    try:
        if not stat.S_ISREG(out.lstat().st_mode):
            raise Refused(
                f"{out} isn't an ordinary file, so it wasn't replaced. {left}"
            )
        text = out.read_bytes()
        if text and not text.startswith(_MARK.encode()):
            raise Refused(
                f"{out} isn't a rule that Beamfind wrote, so it wasn't replaced. {left}"
            )
        out.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        raise Refused(f"couldn't replace {out}: {e.strerror}. {left}") from e


def _write(out: Path, text: str) -> None:
    """Write a new file beside ``out``, read it back, and rename it to ``out``."""
    data = text.encode()
    new = None
    try:
        fd, new = tempfile.mkstemp(prefix=f".{out.name}.", dir=out.parent)
        with open(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        if Path(new).read_bytes() != data:
            raise Refused(f"{out} wasn't written: the file didn't read back the same")
        os.replace(new, out)
    except OSError as e:
        raise Refused(f"{out} wasn't written: {e.strerror}") from e
    finally:
        if new is not None:
            Path(new).unlink(missing_ok=True)


# The service's part of the check


def access(app: App) -> dict:
    """What the service can open of what's plugged in, by its own account and groups:
    ``access_lines`` puts it in words."""
    root = app.scan_root
    if root is None:
        return {"simulated": True}
    nodes = list_usbtmc(root)
    instruments = [
        _instrument(app, node, drivers)
        for node in nodes
        if (drivers := _claimed_by(app, node.vid, node.pid))
    ]
    with_node = {node.usb_path for node in nodes}
    for directory in sorted((root / "bus" / "usb" / "devices").glob("*")):
        # An interface has a colon in its name.
        if ":" in directory.name or directory.name in with_node:
            continue
        device = _scan_attributes(directory, "", [])
        if device and (drivers := _claimed_by(app, device.vid, device.pid)):
            name = _instrument_name(device, drivers)
            instruments.append({"name": name, "node": None})
    cables = []
    for port in _scanned_serial_ports(app, root, setup_tools.DEV_ROOT):
        names = _printable(f"{port.manufacturer} {port.product}").strip()[:40]
        cable = {"name": names or f"{port.vid}:{port.pid}", "unit": port.unit}
        cables.append(cable | _may_open(Path(port.node)))
    return {
        "instruments": instruments,
        "cables": cables,
        "module": _module(root),
        "groups": sorted(_group_name(gid) for gid in _own_groups()),
        "not_set_up": found_not_set_up(app),
        "network": [n for n, u in app.file_config.units.items() if u.address],
        # An instrument that's added but waits for a restart counts.
        "set_up": bool(app.config.units or app.waiting_for_restart),
    }


def _instrument(app: App, node: ScannedNode, drivers: dict[str, type[Driver]]) -> dict:
    found = {"name": _instrument_name(node, drivers)}
    found |= _may_open(setup_tools.DEV_ROOT / Path(node.node).name)
    if any(cls.reauthorize_on_quarantine for cls in drivers.values()):
        assert app.scan_root is not None
        device = app.scan_root / "bus" / "usb" / "devices" / node.usb_path
        reset = device / "authorized"
        found["reset"] = {
            "can_write": os.access(reset, os.W_OK),
            "group": _node_access(reset)[0],
            "joined": _joined(reset),
        }
    return found


def _instrument_name(node: ScannedNode, drivers: dict[str, type[Driver]]) -> str:
    rows = next(iter(drivers.values())).rows_for_pid(node.pid)
    return _usb_name(node, [row.idn_model for row in rows])


def _may_open(node: Path) -> dict:
    """``can_open`` and ``group`` are bench_scan's. ``by`` says how the service gets in:
    as the owner, by the group, as everyone may, or by a desktop "login", which is all
    that's left: systemd puts the account of a login in the node's access list. ``joined``
    says that the group will let it in, once the service starts again."""
    group, can_open = _node_access(node)
    by = None
    with suppress(OSError):
        found = node.stat()
        everyone = stat.S_IROTH | stat.S_IWOTH
        if found.st_uid == os.getuid():
            by = "owner"
        elif found.st_gid in _own_groups():
            by = "group"
        elif found.st_mode & everyone == everyone:
            by = "everyone"
        else:
            by = "login"
    return {
        "node": str(node),
        "group": group,
        "can_open": can_open,
        "by": by,
        "joined": _joined(node),
    }


def _joined(path: Path) -> bool:
    """Whether the group database puts the service's user in ``path``'s group, and the
    service started before that."""
    try:
        group = path.stat().st_gid
        user = pwd.getpwuid(os.getuid())
        groups = os.getgrouplist(user.pw_name, user.pw_gid)
    except OSError, KeyError:
        return False
    return group in groups and group not in _own_groups()


def _own_groups() -> set[int]:
    return {os.getegid(), *os.getgroups()}


def _group_name(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def _module(sysfs_root: Path) -> str:
    """Whether the running kernel has ``usbtmc``, from the lists that modinfo and modprobe
    read: "loaded" (or built in), "available", "absent", or "unknown" where the kernel's
    lists are gone, as after an update on Arch without a reboot."""
    if (sysfs_root / "module" / "usbtmc").exists():
        return "loaded"
    folder = MODULES / os.uname().release

    def lists(name: str) -> bool:
        text = (folder / name).read_text(encoding="utf-8", errors="replace")
        return bool(
            re.search(r"^(?:\S*/)?usbtmc\.ko(?:\.\w+)?(?::|$)", text, re.MULTILINE)
        )

    with suppress(OSError):
        if lists("modules.builtin"):
            return "loaded"
    try:
        return "available" if lists("modules.dep") else "absent"
    except OSError:
        return "unknown"


# The shell's part of the check


@dataclass
class Report:
    """What the check found: lines that say ok or fix, then notes."""

    lines: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fixes: int = 0

    def ok(self, text: str) -> None:
        self.lines.append(_wrapped(text, "  ok    "))

    def fix(self, text: str, *paste: str) -> None:
        self.fixes += 1
        self.lines.append(_wrapped(text, "  fix   "))
        self.paste(*paste)

    def paste(self, *commands: str, before: str = "", after: str = "") -> None:
        """Lines under the last one."""
        self.lines += _pasted(commands, before, after, " " * 8)

    def note(self, text: str, *commands: str, after: str = "") -> None:
        self.notes.append("\n".join(_pasted(commands, text, after, "")))

    def text(self) -> str:
        parts = ["\n".join(self.lines), *self.notes]
        if self.fixes:
            parts.append(f"Then run: {command()} doctor")
        return "\n\n".join(part.rstrip() for part in parts)


def _wrapped(text: str, first: str) -> str:
    return textwrap.fill(
        text,
        width=88,
        initial_indent=first,
        subsequent_indent=" " * len(first),
        break_long_words=False,
        break_on_hyphens=False,
    )


def _pasted(commands: Iterable[str], before: str, after: str, indent: str) -> list[str]:
    parts = [_wrapped(before, indent)] if before else []
    pasted = [
        f"{indent}  {line}" for command in commands for line in command.split("\n")
    ]
    if pasted:
        parts += ["", *pasted, ""]
    return [*parts, _wrapped(after, indent)] if after else parts


def command() -> str:
    """The command's full path, since its folder may not be on PATH."""
    return _own("beamfind")


def _own(name: str) -> str:
    return shlex.quote(str(Path.home() / ".local" / "bin" / name))


def _claude() -> str | None:
    """Claude Code's command, if it's on this computer. Its own installer puts it in a
    folder that may not be on PATH."""
    if shutil.which("claude"):
        return "claude"
    return shutil.which(Path.home() / ".local" / "bin" / "claude")


def host_lines(report: Report, runs: bool) -> None:
    """Whether the service outlives a logout, and Claude Code. ``runs`` says whether the
    service answered."""
    said = _output("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value")
    if said == "yes":
        if runs:
            report.ok("The service runs, and keeps running after you log out.")
    else:
        starts = "The service runs, but" if runs else "Once it runs, the service"
        report.fix(
            f"{starts} stops when you log out. This line keeps it running:",
            "loginctl enable-linger",
        )
    claude = _claude()
    if claude is None:
        report.ok(
            "Claude Code isn't on this computer. That's fine if you use it from another"
            " one."
        )
        return
    version = re.match(r"\d+(?:\.\d+)+", _output(claude, "--version") or "")
    if version is None:
        report.ok(
            f"Claude Code is on this computer. Check that it's {OLDEST} or newer."
        )
    elif _numbers(version[0]) < _numbers(OLDEST):
        report.fix(
            f"Claude Code {version[0]} is too old: Beamfind's approval prompts need"
            f" {OLDEST} or newer. This line updates it:",
            f"{claude} update",
        )
    else:
        report.ok(f"Claude Code {version[0]} is on this computer.")


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _output(*command: str) -> str | None:
    """What a command prints, or None if it fails."""
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=QUICK_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def access_lines(report: Report, answer: dict, share: Path) -> None:
    """The service's answer (``access``) in words. ``share`` is the user's own folder
    that the rule is written to: in /tmp, another account could leave a file of that name
    for root to install."""
    if answer.get("simulated"):
        report.ok("The service runs a simulation, so there's no instrument to check.")
        return
    gaps = _instrument_lines(report, answer)
    cables = []
    for cable in answer["cables"]:
        port, unit = cable["node"], cable["unit"]
        what = f"{port} (`{unit}` in the bench file)"
        if unit is None:
            _other_cable(report, cable, answer, share)
        elif _stays_open(cable):
            report.ok(f"Serial: the service can open {what}{_through(cable)}.")
        elif cable["can_open"] is None:
            report.fix(f"Serial: the service can't find {what}. {_REPLUG}")
        elif cable["joined"]:
            report.fix(f"Serial: the service {_not_yet(cable, what)}")
        else:
            gaps.append(
                f"Serial: the service {_not_yet(cable, what)} The group"
                f" {cable['group']} has it now."
            )
            cables.append(cable)
    for gap in gaps:
        report.fix(gap)
    if gaps:
        usb = len(gaps) > len(cables)
        before, commands, after = _way_in(answer, usb, cables, share)
        report.paste(*commands, before=before, after=after)
    report.note(
        "An instrument that isn't listed is switched off, unplugged or not supported."
    )
    if network := answer.get("network"):  # a service from before it has none
        report.note(
            f"On the network, so not checked here: {', '.join(network)}. Ask"
            " Claude for its status."
        )
    if answer["not_set_up"]:
        report.note(answer["not_set_up"])
    if not report.fixes and not answer["set_up"]:
        _connect_lines(report)


def _connect_lines(report: Report) -> None:
    """How to connect Claude Code, for a bench file with no instrument yet."""
    claude = _claude()
    add = "mcp add --scope user beamfind --"
    where = "Connect Claude Code from the computer it's on."
    if claude is not None:
        claude = shlex.quote(claude)
        report.note(
            "Connect Claude Code on this computer:",
            f"{claude} {add} {_own('beamfind-bridge')}",
        )
        where = "Or connect it from another computer."
    report.note(
        f"{where} Run both lines there. The first tests the connection. Instead of"
        " lab-host, use the name that computer knows this one by, or an alias from its"
        " ~/.ssh/config. ssh must log in with a key, without asking anything. If it"
        " doesn't yet, run `ssh-copy-id lab-host` there first. That needs a key, which"
        " `ssh-keygen` makes.",
        "ssh -o BatchMode=yes lab-host .local/bin/beamfind status",
        f"claude {add} ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host"
        " .local/bin/beamfind-bridge",
    )
    report.note(
        "Then start Claude Code with this line, and type: /mcp__beamfind__setup",
        claude or "claude",
    )


_REPLUG = "Unplug its USB cable and plug it in again."


def _stays_open(found: dict) -> bool:
    return bool(found["can_open"]) and found["by"] != "login"


def _not_yet(found: dict, what: str) -> str:
    """What the service can't do yet, and the way out if that's only a reboot."""
    text = f"can't open {what} yet."
    if found["can_open"]:
        text = (
            f"can open {what} only through a desktop login, and may lose that when you"
            " log out."
        )
    return f"{text} {_joined_text(found)}" if found["joined"] else text


def _through(found: dict) -> str:
    """How the service gets in, where that isn't as the owner."""
    if found["by"] != "group":
        return ""
    return f" through the group {found['group']}, which is fine as it is"


def _joined_text(found: dict) -> str:
    return (
        f"Your account is in the group {found['group']}, and the service started before"
        " that. Reboot."
    )


def _instrument_lines(report: Report, answer: dict) -> list[str]:
    """A line for each USB instrument. Returns the gaps that the udev rule closes."""
    gaps = []
    for found in answer["instruments"]:
        name, node = found["name"], found["node"]
        what = f"the {name} on {node}"
        if node is None:
            _no_node(report, name, answer["module"])
        elif found["can_open"] is None:
            report.fix(f"USB: the service can't find {what}. {_REPLUG}")
        elif not _stays_open(found):
            gap = f"USB: the service {_not_yet(found, what)}"
            if found["joined"]:
                report.fix(gap)
            else:
                gaps.append(gap)
        elif "reset" not in found or found["reset"]["can_write"]:
            reset = " It can reset its USB link too." if "reset" in found else ""
            report.ok(
                f"USB: the service can open {what}{_through(found)}.{reset} Nothing was"
                " sent to it."
            )
        else:
            gap = (
                f"USB: the service can open {what}, but it can't reset its USB link,"
                " which it does if the scope stops answering."
            )
            if found["reset"]["joined"]:
                report.fix(f"{gap} {_joined_text(found['reset'])}")
            else:
                gaps.append(gap)
    return gaps


def _no_node(report: Report, name: str, module: str) -> None:
    """An instrument on the USB bus that Linux gave no ``usbtmc`` node."""
    seen = f"USB: the {name} is plugged in, but"
    if module == "available":
        report.fix(
            f"{seen} Linux's module for USB instruments, usbtmc, isn't loaded. This line"
            " loads it:",
            "sudo modprobe usbtmc",
        )
    elif module == "absent":
        report.fix(
            f"{seen} this computer's kernel has no usbtmc module, so Beamfind can't reach"
            " USB instruments with it. On Ubuntu, the module may be in the package"
            f" linux-modules-extra-{os.uname().release}. Otherwise it needs a kernel that"
            " has the module."
        )
    elif module == "unknown":
        report.fix(
            f"{seen} the modules of the kernel that's running are gone. That happens when"
            " the kernel is updated. Reboot."
        )
    else:
        report.fix(
            f"{seen} Linux made no /dev/usbtmc file for it. {_REPLUG} If that doesn't"
            " help, check in its menu that USB is its remote interface."
        )


def _other_cable(report: Report, cable: dict, answer: dict, share: Path) -> None:
    """A serial cable outside the bench file: not a gap, since it may be anything."""
    seen = f"{cable['node']} ({cable['name']}) isn't in the bench file. It may be anything."
    if _stays_open(cable):
        report.note(
            f"{seen} If it's an instrument, the service can open it: ask Claude to set up"
            " the bench."
        )
    elif cable["can_open"] is None:
        report.note(f"{seen} The service can't find its port.")
    elif cable["joined"]:
        report.note(f"{seen} The service {_not_yet(cable, 'it')}")
    else:
        before, commands, after = _way_in(answer, False, [cable], share)
        use = (
            f"{seen} The service {_not_yet(cable, 'it')} If it's an instrument, paste"
            f" what's below. {before}"
        )
        report.note(use, *commands, after=after)


def _way_in(
    answer: dict, usb: bool, cables: Sequence[dict], share: Path
) -> tuple[str, list[str], str]:
    """What to paste so that the service can open the USB instruments (``usb``) and
    ``cables``: a sentence before it, the lines and a sentence after."""
    user = pwd.getpwuid(os.getuid())
    others = _other_accounts(user.pw_name)
    if _ACCOUNT.fullmatch(user.pw_name) and not others:
        named = [f"--cable {Path(cable['node']).name}" for cable in cables]
        ports = "".join(f"{cable['node']} and " for cable in cables)
        before = (
            f"This lets your account open {ports}every USB instrument that Beamfind"
            " supports. It asks for your password. No reboot is needed."
        )
        return before, [_install(share / _account_file(user.pw_name), *named)], ""
    name = shlex.quote(user.pw_name)
    groups = os.getgrouplist(user.pw_name, user.pw_gid)
    commands = []
    if usb:
        try:
            joined = grp.getgrnam(SHARED_GROUP).gr_gid in groups
        except KeyError:
            joined = False
            commands.append(f"sudo groupadd --system {SHARED_GROUP}")
        if not joined:
            commands.append(f"sudo usermod -aG {SHARED_GROUP} {name}")
        commands.append(_install(share / SHARED_FILE, f"--group {SHARED_GROUP}"))
    # No line may put an account in root's group.
    ports = {cable["group"] for cable in cables} - {None, "root"}
    commands += [f"sudo usermod -aG {shlex.quote(g)} {name}" for g in sorted(ports)]
    why = (
        f"Another account's rule is installed ({others[0]}), so use a group instead."
        if others
        else "Your account's name can't go into a udev rule, so use a group."
    )
    after = ""
    if ports or SHARED_GROUP not in answer["groups"]:
        after = "Then reboot: the service gets a new group only when it starts again."
    return f"{why} These lines ask for your password.", commands, after


def _install(file: Path, *options: str) -> str:
    """One chain, so that a rule that wasn't written is never installed. It ends once
    udev has applied the rule, so the next check sees that."""
    rule = shlex.quote(str(file))
    made = " ".join([command(), "udev-rule", *options, "--out", rule])
    return (
        f"{made} \\\n  && sudo install -m 0644 {rule} {RULES_DIR}/ \\\n"
        "  && sudo udevadm control --reload && sudo udevadm trigger --settle"
    )
