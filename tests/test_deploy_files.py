"""Deployment checks with a fake home and no sockets or systemd."""

import configparser
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from beamfind import daemon
from beamfind.app import App
from beamfind.bridge import is_turn_off
from beamfind.config import load_bench
from beamfind.registry import REQUIRES_USER_INTERACTION

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
HOOK = DEPLOY / "git/post-receive"
SYSTEMD = DEPLOY / "systemd"
PERMISSIONS = DEPLOY / "claude" / "permissions.json"
FIRST = "1" * 40
SECOND = "2" * 40
THIRD = "3" * 40
UNITS = ("beamfind.socket", "beamfind.service")
RELOAD = ["systemctl", "--user", "daemon-reload"]
ENABLE = ["systemctl", "--user", "enable", "--now", "beamfind.socket"]
PROMOTE = "The new release is ready, but the older one still runs."
CHECKED = "\nBeamfind is installed.\n\nthe check\n"
UPDATED = f"""
{PROMOTE}
Turn every output off, then switch to the new one:

  BIN/beamfind restart

When that has worked, check it:

  BIN/beamfind doctor
"""
OUTDATED = """
The new release is ready. The older one can't start again with this bench file or these
drivers (above). So turn every output off now, then switch to the new one:

  BIN/beamfind restart

When that has worked, check it:

  BIN/beamfind doctor
"""
UNCHANGED = "The release that you had stays installed: nothing was changed.\n"

GIT = """\
set -eu
locked() {
    if "$TEST_PYTHON" -c 'import fcntl, sys; fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$HOME/.local/share/beamfind/deploy.lock"; then
        printf '%s without the deploy lock\n' "$1" >&2
        exit 1
    fi
}
case "$*" in
    'rev-parse --verify HEAD^{commit}'|'rev-parse --verify topic^{commit}')
        printf '%s\n' "$TEST_COMMIT"
        ;;
    "rev-parse --verify $TEST_COMMIT^{commit}")
        [ "${GIT_DIR+x}" != x ]
        [ "$PWD" = "$HOME/Work/Beamfind" ]
        printf '%s\n' "$TEST_COMMIT"
        ;;
    'rev-parse --verify --quiet refs/heads/main^{commit}')
        # Where main points: TEST_COMMIT, or nothing (TEST_NO_MAIN). Read only
        # while the hook holds the deploy lock.
        [ "${GIT_DIR+x}" != x ]
        [ "$PWD" = "$HOME/Work/Beamfind" ]
        locked 'main was read'
        [ "${TEST_NO_MAIN:-}" != yes ] || exit 1
        printf '%s\n' "$TEST_COMMIT"
        ;;
    "archive $TEST_COMMIT")
        # Two pushes at once would build over each other without it.
        [ "${FAIL_ARCHIVE:-}" = yes ] || locked 'a release was built'
        tar -cf - -C "$TEST_ARCHIVES/$TEST_COMMIT" deploy
        if [ "${FAIL_ARCHIVE:-}" = yes ]; then
            printf 'simulated git archive failure\n' >&2
            exit 7
        fi
        ;;
    *) printf 'unexpected git arguments: %s\n' "$*" >&2; exit 1 ;;
esac
"""

SYSTEMCTL = """\
#!/bin/sh
set -eu
{ printf systemctl; printf '|%s' "$@"; printf '\n'; } >> "$TEST_LOG"
case "$*" in
    '--user is-enabled beamfind.socket')
        printf 'disabled\n'
        exit 1
        ;;
    '--user is-active beamfind.socket beamfind.service')
        printf 'inactive\ninactive\n'
        exit 3
        ;;
    '--user enable --now beamfind.socket')
        if [ -n "${TEST_ENABLE_UNITS:-}" ]; then
            for unit in beamfind.socket beamfind.service; do
                cmp "$TEST_ENABLE_UNITS/$unit" "$HOME/.config/systemd/user/$unit"
            done
        fi
        ;;
esac
"""

UV = """\
set -eu
[ "$#" -eq 5 ]
[ "$1 $2 $3 $4" = 'sync --frozen --no-dev --project' ]
printf 'uv|%s|%s|%s|%s|%s|%s\n' "$@" "${UV_PYTHON_PREFERENCE:-}" >> "$TEST_LOG"
if [ -n "${TEST_UV_GATE:-}" ]; then
    while [ ! -e "$TEST_UV_GATE" ]; do sleep 0.05; done
fi
bin="$5/.venv/bin"
mkdir -p "$bin"
for name in beamfindd python beamfind; do
    cat > "$bin/$name" <<'STUB'
#!/bin/sh
set -eu
complete=building
if [ -f "${0%/.venv/bin/*}/COMPLETE" ]; then
    complete=complete
fi
{
    printf '%s|%s|%s' "$0" "$PWD" "$complete"
    for arg do
        printf '|%s' "$arg"
    done
    printf '\n'
} >> "$TEST_LOG"
if [ "${0##*/}" = beamfind ] && [ "${1:-}" = restart ]; then
    exec "$TEST_PYTHON" -m beamfind.cli "$@"
fi
if [ "${0##*/}" = beamfind ] && [ "${1:-}" = doctor ]; then
    printf 'the check\n'
    if ( : >&9 ) 2>/dev/null; then printf 'has the lock descriptor\n'; fi
    case ":$PATH:" in *":$HOME/.local/bin:"*) printf 'has another PATH\n' ;; esac
    "$TEST_PYTHON" -c 'import fcntl, sys; fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$HOME/.local/share/beamfind/deploy.lock" || printf 'ran under the lock\n'
    exit "${TEST_DOCTOR_EXIT:-0}"
fi
if [ "${0##*/}" = python ]; then
    if [ "${FAIL_BRIDGE:-}" = yes ] ||
        { [ "${FAIL_COMPLETE_BRIDGE:-}" = yes ] && [ "$complete" = complete ]; }; then
        printf 'simulated bridge smoke failure\n' >&2
        exit 8
    fi
fi
if [ "${1:-}" = --check ] && [ "$3" = "${REJECT_BENCH:-}" ]; then
    case $0 in
        "${REJECTED_BY:-}"*)
            printf 'simulated invalid bench file: %s\n' "$3" >&2
            exit 2
            ;;
    esac
fi
STUB
    chmod +x "$bin/$name"
done
"""

BEAMFIND = """\
import fcntl, os, sys
from pathlib import Path

assert sys.argv[1:] == ["restart"]
base = Path.home() / ".local/share/beamfind"
with (base / "deploy.lock").open() as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    pending = (base / "pending").resolve(strict=True)
    assert (pending / "COMPLETE").is_file()
    with Path(os.environ["TEST_LOG"]).open("a") as log:
        print(f"beamfind|restart|{pending.name}", file=log)
code = int(os.environ.get("TEST_RESTART_EXIT", "0"))
if code:
    print({
        3: "supply: output CH1 is on",
        4: "couldn't ask the service whether the bench is idle",
        5: "the new release didn't come up",
    }[code], file=sys.stderr)
sys.exit(code)
"""


def write_executable(path, script):
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def bench_config(tmp_path):
    config = tmp_path / "bench.toml"
    example = (DEPLOY / "bench.example.toml").read_text(encoding="utf-8")
    state_dir = json.dumps(str(tmp_path / "state"))
    config.write_text(f"state_dir = {state_dir}\n{example}", encoding="utf-8")
    return config


@pytest.mark.parametrize(
    ("name", "driver"),
    [
        ("supply", "keithley2230"),
        ("supply-rigol", "rigol_dp800"),
        ("scope", "tek_mso2000"),
        ("meter", "dmm4020"),
        ("generator", "tek_afg"),
        ("load", "owon_oel"),
    ],
)
def test_each_small_example_bench_passes_the_check(tmp_path, name, driver):
    """deploy/examples/ has a bench file for each family's instruments, and each
    passes ``beamfindd --check`` by itself."""
    example = (DEPLOY / "examples" / f"{name}.toml").read_text(encoding="utf-8")
    config = tmp_path / "bench.toml"
    state_dir = json.dumps(str(tmp_path / "state"))
    config.write_text(f"state_dir = {state_dir}\n{example}", encoding="utf-8")
    bench = daemon.check_bench(config, drivers_dir=None)
    assert [unit.driver for unit in bench.units.values()] == [driver]


def test_example_bench_loads(bench_config):
    bench = load_bench(bench_config)
    assert {name: unit.instrument_serial for name, unit in bench.units.items()} == {
        "supply": "1234567",
        "scope": "C000000",
        "meter": "1234567",
        "afg": "1234567",
        "load": "1234567",
    }
    afg = bench.units["afg"]
    assert afg.driver == "tek_afg"
    assert afg.usb_serial == afg.instrument_serial == "1234567"
    assert afg.wiring_date
    assert afg.limits == {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
    assert afg.wiring == {"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"}
    meter = bench.units["meter"]
    assert meter.driver == "fluke45" and meter.instrument_serial == "1234567"
    assert (meter.usb_vid, meter.usb_pid, meter.usb_serial) == (
        "0403",
        "6001",
        "A1B2C3D4",
    )
    assert (meter.baud, meter.data_bits, meter.parity, meter.stop_bits) == (
        9600,
        8,
        "none",
        1,
    )
    assert meter.flow_control == "none" and meter.current_jack == "10A"
    assert meter.wiring_date and not meter.limits
    assert meter.wiring == {
        "volts": "Across the 10 Ω load on supply CH1",
        "current": "10 A input in series with the CH1 load",
        "connector": "USB-serial cable only on the DB-9",
    }
    scope = bench.units["scope"]
    assert scope.driver == "tek_mso2000"
    assert scope.usb_serial == scope.instrument_serial == "C000000"
    assert scope.fixture_revision == 1 and scope.wiring_date
    assert not scope.limits
    assert scope.wiring == {
        "CH1": "AFG output",
        "CH2": "supply CH2",
        "CH3": "AFG trigger output",
        "CH4": "mains transformer",
    }


class FakeInstall:
    def __init__(self, home, bench_config):
        self.home = home
        self.base = home / ".local/share/beamfind"
        self.bin = home / ".local/bin"
        self.units = home / ".config/systemd/user"
        self.bench = home / ".config/beamfind/bench.toml"
        self.archives = home / "archives"
        self.log = home / "calls"
        self.checkout = home / "Work/Beamfind"
        self.git_dir = self.checkout / ".git"
        self.hook = self.git_dir / "hooks/post-receive"
        self.hook.parent.mkdir(parents=True)
        shutil.copytree(DEPLOY, self.checkout / "deploy")
        stubs = self.stubs = home / "test 'uv' & bin"
        stubs.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "TEST_ARCHIVES": str(self.archives),
            "TEST_LOG": str(self.log),
            "TEST_PYTHON": sys.executable,
        }
        write_executable(stubs / "git", "#!/bin/sh\n" + GIT)
        write_executable(stubs / "uv", "#!/bin/sh\n" + UV)
        write_executable(stubs / "systemctl", SYSTEMCTL)
        if sys.platform == "darwin":
            self._python_stub(
                stubs / "mv",
                "import os, sys\n"
                "assert len(sys.argv) == 4 and sys.argv[1] == '-T'\n"
                "os.replace(sys.argv[2], sys.argv[3])\n",
            )
            self._python_stub(
                stubs / "realpath",
                "import os, sys\n"
                "assert len(sys.argv) == 3 and sys.argv[1] == '-m'\n"
                "print(os.path.realpath(sys.argv[2], strict=os.path.ALLOW_MISSING))\n",
            )
        if shutil.which("flock") is None:
            self._python_stub(
                stubs / "flock",
                "import fcntl, sys\n"
                "assert sys.argv[1] == '-x'\n"
                "fcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX)\n",
            )
        for commit in (FIRST, SECOND, THIRD):
            archived = self.archives / commit / "deploy"
            (archived / "systemd").mkdir(parents=True)
            for name in UNITS:
                (archived / "systemd" / name).write_text(f"# {name} {commit}\n")
            (archived / "lib.sh").write_text(f"#!/bin/sh\n# {commit}\n")
            shutil.copyfile(bench_config, archived / "bench.example.toml")

    @staticmethod
    def _python_stub(path, script):
        write_executable(
            path,
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c "
            f'{shlex.quote(script)} "$@"\n',
        )

    def release(self, commit):
        return self.base / "releases" / commit

    def run(self, *command, commit=FIRST, **flags):
        return subprocess.run(
            command,
            check=False,
            cwd=DEPLOY.parent,
            env=self.env | {"TEST_COMMIT": commit} | flags,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def install(self, commit=FIRST, **flags):
        return self.run(
            "sh", self.checkout / "deploy/install.sh", commit=commit, **flags
        )

    def push(self, commit=SECOND, *, refs=None, **flags):
        if refs is None:
            refs = f"{FIRST} {commit} refs/heads/main\n"
        return subprocess.run(
            [self.hook],
            check=False,
            cwd=self.git_dir,
            env=self.env
            | {
                "TEST_COMMIT": commit,
                "GIT_DIR": ".",
                "PATH": os.defpath,
            }
            | flags,
            input=refs,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def calls(self):
        return [line.split("|") for line in self.log.read_text().splitlines()]

    def systemctl_calls(self):
        return [call for call in self.calls() if call[0] == "systemctl"]


@pytest.fixture
def sandbox(tmp_path, bench_config):
    return FakeInstall(tmp_path, bench_config)


@pytest.fixture
def hooked(sandbox):
    shutil.copyfile(DEPLOY / "lib.sh", sandbox.archives / FIRST / "deploy/lib.sh")
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    sandbox._python_stub(sandbox.bin / "beamfind", BEAMFIND)
    sandbox.log.write_text("")
    return sandbox


def test_permissions_allow_no_marked_tool(bench_config):
    allow = json.loads(PERMISSIONS.read_bytes())["permissions"]["allow"]
    tools = App(load_bench(bench_config)).registry.mcp_tools()
    marked = {
        f"mcp__beamfind__{tool.name}"
        for tool in tools
        if (tool.meta or {}).get(REQUIRES_USER_INTERACTION)
    }
    assert {"mcp__beamfind__bench_arm", "mcp__beamfind__supply_output_on"} <= marked
    assert not marked.intersection(allow)
    assert all("*" not in rule for rule in allow)


def test_permissions_file_matches_print_permissions(bench_config, capsys):
    # The checked-in permission set is for the supply alone.
    supply, _, _ = bench_config.read_text().partition("[units.scope]")
    bench_config.write_text(supply)
    assert daemon.main(["--print-permissions", "--config", str(bench_config)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert PERMISSIONS.read_bytes() == captured.out.encode("utf-8")


def test_example_permissions_match_the_unmarked_list(bench_config, capsys):
    assert daemon.main(["--print-permissions", "--config", str(bench_config)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    names = (DEPLOY / "unmarked-tools.txt").read_text().splitlines()
    assert "bench_file_read" in names
    assert "bench_scan" in names
    expected = {"permissions": {"allow": [f"mcp__beamfind__{n}" for n in names]}}
    assert captured.out == json.dumps(expected, indent=2) + "\n"
    example = PERMISSIONS.with_name("permissions.example.json")
    assert example.read_bytes() == captured.out.encode("utf-8")


def test_the_bridge_passes_on_late_only_what_turns_off(bench_config, tmp_path):
    """The bridge goes by a tool's name alone. With every kind of instrument on the
    bench, the names it passes on however late are ``bench_safe`` and the off tool of
    each instrument with outputs, and no tool that needs approval is among them."""
    app = daemon.build_app(bench_config, drivers_dir=tmp_path, simulate=True)
    late = [spec for spec in app.registry.specs() if is_turn_off(spec.name)]
    assert {spec.name for spec in late} == {
        "bench_safe",
        *(
            f"{unit}_{driver.turn_off_suffix}"
            for unit, driver in app.drivers.items()
            if driver.output_bearing
        ),
    }
    assert len(late) == 4  # bench_safe, and the supply's, generator's and load's
    assert not any(spec.marked for spec in late)


def test_unit_files_pair():
    socket = configparser.ConfigParser(interpolation=None)
    service = configparser.ConfigParser(interpolation=None)
    socket.optionxform = service.optionxform = str
    with (SYSTEMD / "beamfind.socket").open() as file:
        socket.read_file(file)
    with (SYSTEMD / "beamfind.service").open() as file:
        service.read_file(file)
    assert dict(socket["Socket"]) == {
        "ListenStream": "%t/beamfind/mcp.sock",
        "SocketMode": "0600",
        "DirectoryMode": "0700",
        "Accept": "no",
        "Service": "beamfind.service",
    }
    assert (SYSTEMD / socket["Socket"]["Service"]).is_file()
    assert socket["Install"]["WantedBy"] == "sockets.target"
    assert service["Unit"]["Requires"] == "beamfind.socket"
    assert dict(service["Service"]) == {
        "ExecStart": "%h/.local/share/beamfind/current/.venv/bin/beamfindd"
        " --config %h/.config/beamfind/bench.toml",
        "Restart": "on-failure",
        "TimeoutStopSec": "90",
        "KillMode": "mixed",
    }


def test_claude_server_uses_ssh_bridge():
    assert json.loads((DEPLOY / "claude/mcp-server.json").read_bytes()) == {
        "type": "stdio",
        "command": "ssh",
        "args": [
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=15",
            "lab-host",
            "~/.local/bin/beamfind-bridge",
        ],
    }


def test_claude_server_runs_the_shim_install_writes(sandbox):
    """The ssh command names the bridge by its path, because a non-login ssh
    command's PATH often lacks ~/.local/bin (as on Debian and Ubuntu). Claude Code
    runs ssh without a local shell, so the remote shell expands the tilde: to the
    shim install.sh writes."""
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    remote = json.loads((DEPLOY / "claude/mcp-server.json").read_bytes())["args"][-1]
    expanded = sandbox.run("sh", "-c", f"printf '%s' {remote}")
    assert expanded.returncode == 0, expanded.stderr
    shim = Path(expanded.stdout)
    assert shim == sandbox.bin / "beamfind-bridge"
    assert os.access(shim, os.X_OK)
    done = sandbox.run(remote.replace("~", str(sandbox.home), 1), "--help")
    assert done.returncode == 0, done.stderr
    assert sandbox.calls()[-1][-4:] == ["-I", "-m", "beamfind.bridge", "--help"]


def test_install_writes_a_starter_bench_file(sandbox, bench_config, monkeypatch):
    monkeypatch.setenv("HOME", str(sandbox.home))
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    starter = sandbox.bench.read_text()
    assert "/mcp__beamfind__setup" in starter and "deploy/bench.example.toml" in starter
    assert tomllib.loads(starter) == {"units": {}}
    assert daemon.main(["--check", "--config", str(sandbox.bench)]) == 0
    assert sandbox.systemctl_calls() == [RELOAD, ENABLE]

    shutil.copyfile(bench_config, sandbox.bench)
    before = sandbox.bench.stat()
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    assert sandbox.bench.read_bytes() == bench_config.read_bytes()
    assert sandbox.bench.stat().st_ino == before.st_ino
    assert sandbox.bench.stat().st_mtime_ns == before.st_mtime_ns


def test_install_sets_up_the_release_and_shims(sandbox):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    assert sandbox.systemctl_calls() == [RELOAD, ENABLE]
    assert (sandbox.base / "current").resolve() == sandbox.release(FIRST)
    assert not (sandbox.base / "pending").is_symlink()
    archived = sandbox.release(FIRST) / "deploy"
    assert (sandbox.base / "lib.sh").read_bytes() == (archived / "lib.sh").read_bytes()
    for name in UNITS:
        assert (sandbox.units / name).read_bytes() == (
            archived / "systemd" / name
        ).read_bytes()
    for name, executable, options in (
        ("beamfind", "beamfind", []),
        ("beamfindd", "beamfindd", []),
        ("beamfind-bridge", "python", ["-I", "-m", "beamfind.bridge"]),
    ):
        shim = sandbox.bin / name
        assert os.access(shim, os.X_OK)
        done = sandbox.run(shim, "two words", "")
        assert done.returncode == 0, done.stderr
        assert sandbox.calls()[-1] == [
            str(sandbox.base / "current/.venv/bin" / executable),
            str(DEPLOY.parent),
            "complete",
            *options,
            "two words",
            "",
        ]


def test_release_named_by_commit_and_marked_complete(sandbox):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    release = sandbox.release(FIRST)
    assert (release / "RELEASE").read_text() == FIRST + "\n"
    assert (release / "COMPLETE").is_file()
    check = [
        str(sandbox.base / "current/.venv/bin/beamfindd"),
        str(sandbox.checkout),
        "complete",
        "--check",
        "--config",
        str(sandbox.bench),
    ]
    doctor = [
        str(sandbox.base / "current/.venv/bin/beamfind"),
        str(sandbox.checkout),
        "complete",
        "doctor",
    ]
    assert sandbox.calls() == [
        [
            "uv",
            "sync",
            "--frozen",
            "--no-dev",
            "--project",
            str(release),
            "only-managed",
        ],
        [
            str(release / ".venv/bin/beamfindd"),
            "/",
            "building",
            "--check",
            "--config",
            str(release / "deploy/bench.example.toml"),
        ],
        [
            str(release / ".venv/bin/python"),
            "/",
            "building",
            "-I",
            "-m",
            "beamfind.bridge",
            "--help",
        ],
        RELOAD,
        check,
        ENABLE,
        doctor,
    ]
    sandbox.log.unlink()
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    daemon_call, bridge_call, reload, checked, enable, asked = sandbox.calls()
    assert daemon_call[:3] == [str(release / ".venv/bin/beamfindd"), "/", "complete"]
    assert bridge_call[:3] == [str(release / ".venv/bin/python"), "/", "complete"]
    assert reload == RELOAD
    assert checked == check and enable == ENABLE and asked == doctor


@pytest.mark.parametrize("rebuild_fails", [False, True])
def test_unlinked_complete_release_with_failed_smoke_is_rebuilt(sandbox, rebuild_fails):
    for commit in (FIRST, SECOND, THIRD):
        done = sandbox.install(commit)
        assert done.returncode == 0, done.stderr
    release = sandbox.release(SECOND)
    leftover = release / "from-complete-build"
    leftover.touch()
    sandbox.log.unlink()

    done = sandbox.install(
        SECOND,
        FAIL_COMPLETE_BRIDGE="yes",
        FAIL_BRIDGE="yes" if rebuild_fails else "no",
    )
    assert (done.returncode != 0) == rebuild_fails, done.stderr
    assert "simulated bridge smoke failure" in done.stderr
    assert not leftover.exists()
    assert (release / "COMPLETE").is_file() != rebuild_fails
    assert (sandbox.base / "current").readlink() == sandbox.release(FIRST)
    assert (sandbox.base / "pending").readlink() == (
        sandbox.release(THIRD) if rebuild_fails else release
    )
    calls = sandbox.calls()
    assert calls[1][:3] == [str(release / ".venv/bin/python"), "/", "complete"]
    assert calls[2][0] == "uv"
    assert calls[4][:3] == [str(release / ".venv/bin/python"), "/", "building"]
    assert sandbox.systemctl_calls() == ([] if rebuild_fails else [RELOAD, ENABLE])


@pytest.mark.parametrize("links", [("current",), ("pending",), ("current", "pending")])
def test_linked_complete_release_with_failed_smoke_is_preserved(sandbox, links):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    commit = FIRST if "current" in links else SECOND
    if commit == SECOND:
        done = sandbox.install(commit)
        assert done.returncode == 0, done.stderr

    release = sandbox.release(commit)
    leftover = release / "from-complete-build"
    leftover.touch()
    alias = sandbox.base / "release-alias"
    alias.symlink_to(release.relative_to(sandbox.base))
    for name in links:
        link = sandbox.base / name
        link.unlink(missing_ok=True)
        link.symlink_to(alias.name)
    sandbox.log.unlink()

    done = sandbox.install(commit, FAIL_COMPLETE_BRIDGE="yes")
    assert done.returncode != 0
    assert "simulated bridge smoke failure" in done.stderr
    assert f"referenced by {', '.join(links)}" in done.stderr
    assert leftover.is_file()
    assert (release / "COMPLETE").is_file()
    for name in links:
        assert (sandbox.base / name).readlink() == Path(alias.name)
    assert sandbox.calls() == [
        [
            str(release / ".venv/bin/beamfindd"),
            "/",
            "complete",
            "--check",
            "--config",
            str(release / "deploy/bench.example.toml"),
        ],
        [
            str(release / ".venv/bin/python"),
            "/",
            "complete",
            "-I",
            "-m",
            "beamfind.bridge",
            "--help",
        ],
    ]


@pytest.mark.parametrize("exists", [True, False])
def test_linked_incomplete_release_is_preserved(sandbox, exists):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    release = sandbox.release(SECOND)
    marker = release / "from-incomplete-build"
    if exists:
        release.mkdir()
        marker.touch()
    pending = sandbox.base / "pending"
    target = release.relative_to(sandbox.base)
    pending.symlink_to(target)
    sandbox.log.write_text("")

    done = sandbox.install(SECOND)
    assert done.returncode != 0
    assert "referenced by pending" in done.stderr
    assert marker.is_file() == exists
    assert release.exists() == exists
    assert pending.readlink() == target
    assert sandbox.calls() == []


def test_smoke_runs_from_root(sandbox):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    daemon_call, bridge_call = sandbox.calls()[1:3]
    assert daemon_call[1] == bridge_call[1] == "/"


@pytest.mark.parametrize(
    ("flag", "says"),
    [
        ("FAIL_BRIDGE", "simulated bridge smoke failure"),
        ("REJECT_BENCH", "simulated invalid bench file"),
    ],
)
def test_failed_smoke_leaves_current_untouched(sandbox, flag, says):
    for commit in (FIRST, SECOND):
        done = sandbox.install(commit)
        assert done.returncode == 0, done.stderr
    sandbox.log.unlink()
    value = str(sandbox.bench) if flag == "REJECT_BENCH" else "yes"
    done = sandbox.install(THIRD, **{flag: value})
    assert done.returncode != 0
    assert says in done.stderr and done.stderr.endswith(UNCHANGED)
    assert not (sandbox.release(THIRD) / "COMPLETE").exists()
    assert (sandbox.base / "current").resolve() == sandbox.release(FIRST)
    assert (sandbox.base / "pending").resolve() == sandbox.release(SECOND)
    assert sandbox.systemctl_calls() == []
    marker = sandbox.release(THIRD) / "from-incomplete-build"
    marker.touch()
    done = sandbox.install(THIRD)
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    assert (sandbox.release(THIRD) / "COMPLETE").is_file()


def test_second_install_sets_pending_not_current(sandbox):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    installed = {name: (sandbox.units / name).read_bytes() for name in UNITS}
    (sandbox.base / "pending").symlink_to(sandbox.release(FIRST))
    done = sandbox.install(SECOND)
    assert done.returncode == 0, done.stderr
    assert PROMOTE in done.stdout
    assert (sandbox.base / "current").resolve() == sandbox.release(FIRST)
    assert (sandbox.base / "pending").resolve() == sandbox.release(SECOND)
    for name, original in installed.items():
        assert (sandbox.units / name).read_bytes() == original
        assert (
            sandbox.release(SECOND) / "deploy/systemd" / name
        ).read_bytes() != original
    assert sandbox.systemctl_calls() == [RELOAD, ENABLE, RELOAD, ENABLE]


def test_commissioning_enables_socket_with_the_promoted_releases_units(
    sandbox, bench_config
):
    first_units = sandbox.release(FIRST) / "deploy/systemd"
    second_units = sandbox.release(SECOND) / "deploy/systemd"
    current = sandbox.base / "current"
    done = sandbox.install(FIRST)
    assert done.returncode == 0, done.stderr
    assert current.resolve() == sandbox.release(FIRST)
    for name in UNITS:
        assert (sandbox.units / name).read_bytes() == (first_units / name).read_bytes()

    done = sandbox.install(SECOND)
    assert done.returncode == 0, done.stderr
    assert current.resolve() == sandbox.release(FIRST)
    assert (sandbox.base / "pending").resolve() == sandbox.release(SECOND)
    for name in UNITS:
        assert (sandbox.units / name).read_bytes() == (first_units / name).read_bytes()
        assert (first_units / name).read_bytes() != (second_units / name).read_bytes()

    sandbox.log.unlink()
    done = sandbox.run(
        sandbox.bin / "beamfind",
        "restart",
        BEAMFIND_SOCKET=str(sandbox.home / "unused.sock"),
    )
    assert done.returncode == 0, done.stderr
    assert current.resolve() == sandbox.release(SECOND)
    assert not (sandbox.base / "pending").is_symlink()
    for name in UNITS:
        assert (sandbox.units / name).read_bytes() == (second_units / name).read_bytes()
    promotion_calls = [
        ["systemctl", "--user", "is-enabled", "beamfind.socket"],
        ["systemctl", "--user", "is-active", *UNITS],
        RELOAD,
    ]
    assert sandbox.systemctl_calls() == promotion_calls

    assert tomllib.loads(sandbox.bench.read_text()) == {"units": {}}
    shutil.copyfile(bench_config, sandbox.bench)
    done = sandbox.install(SECOND, TEST_ENABLE_UNITS=str(second_units))
    assert done.returncode == 0, done.stderr
    assert f"release {SECOND} is already current" in done.stdout
    assert PROMOTE not in done.stdout
    assert current.resolve() == sandbox.release(SECOND)
    assert not (sandbox.base / "pending").is_symlink()
    assert sandbox.systemctl_calls() == [*promotion_calls, RELOAD, ENABLE]


@pytest.mark.parametrize("staged", [False, True])
def test_install_at_the_current_commit_leaves_pending_alone(sandbox, staged):
    """L538, L577: rerunning install.sh at the commit current already runs says so
    and asks for no promotion. pending stays as it was: absent, or naming another
    release, which the output points out."""
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    pending = sandbox.base / "pending"
    if staged:
        done = sandbox.install(SECOND)
        assert done.returncode == 0, done.stderr
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    assert f"release {FIRST} is already current" in done.stdout
    assert PROMOTE not in done.stdout
    assert (sandbox.base / "current").readlink() == sandbox.release(FIRST)
    if staged:
        assert pending.readlink() == sandbox.release(SECOND)
        assert f"pending still names {sandbox.release(SECOND)}" in done.stdout
    else:
        assert not pending.is_symlink()
        assert "pending" not in done.stdout


def test_socket_enable_requires_valid_bench(sandbox, bench_config):
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    sandbox.log.unlink()
    assert tomllib.loads(sandbox.bench.read_text()) == {"units": {}}
    shutil.copyfile(bench_config, sandbox.bench)
    current_daemon = str(sandbox.base / "current/.venv/bin/beamfindd")
    # Build pending against the live bench, then commission the current release.
    done = sandbox.install(SECOND)
    assert done.returncode == 0, done.stderr
    assert sandbox.calls()[1][-2:] == ["--config", str(sandbox.bench)]
    assert sandbox.systemctl_calls() == [RELOAD, ENABLE]
    check, enable = sandbox.calls()[-2:]
    assert check[0] == current_daemon
    assert check[-3:] == ["--check", "--config", str(sandbox.bench)]
    assert enable == ENABLE
    assert sandbox.bench.read_bytes() == bench_config.read_bytes()
    # A release that can't read it isn't ready, though its build is complete.
    done = sandbox.install(SECOND, REJECT_BENCH=str(sandbox.bench))
    assert done.returncode != 0 and "is ready" not in done.stdout


def test_invalid_bench_on_reinstall_at_current_commit_does_not_rebuild(sandbox):
    """L540: an existing bench file that fails --check is reported as such, with
    the check's own message, and the exit isn't 0; the socket isn't enabled."""
    done = sandbox.install()
    assert done.returncode == 0, done.stderr
    release = sandbox.release(FIRST)
    marker = release / "from-complete-build"
    marker.touch()
    assert tomllib.loads(sandbox.bench.read_text()) == {"units": {}}
    sandbox.bench.write_text("invalid bench\n")
    sandbox.log.unlink()

    done = sandbox.install(REJECT_BENCH=str(sandbox.bench))
    assert done.returncode != 0
    assert f"simulated invalid bench file: {sandbox.bench}" in done.stderr
    assert f"{sandbox.bench} failed its check" in done.stderr
    assert "write the bench file" not in done.stdout + done.stderr
    assert (sandbox.base / "current").readlink() == release
    assert (release / "COMPLETE").is_file()
    assert marker.is_file()
    daemon_call, bridge_call, reload, config_call = sandbox.calls()
    assert daemon_call[-2:] == ["--config", str(release / "deploy/bench.example.toml")]
    assert bridge_call[0] == str(release / ".venv/bin/python")
    assert reload == RELOAD
    assert config_call[0] == str(sandbox.base / "current/.venv/bin/beamfindd")
    assert config_call[-2:] == ["--config", str(sandbox.bench)]


@pytest.mark.parametrize(
    ("found", "before", "ends"),
    [
        ("0", None, CHECKED),
        ("1", None, CHECKED),
        ("0", FIRST, CHECKED),
        ("2", SECOND, UPDATED),  # a release without the check calls it a usage error
        ("0", SECOND, OUTDATED),
    ],
    ids=["clean", "a fix", "a rerun", "an update", "the older can't start again"],
)
def test_install_ends_with_the_check_or_what_to_run(sandbox, found, before, ends):
    """The check runs once the deploy lock is free, and only if the installed release
    is the one the commands run. What it finds doesn't fail the install. Nor does a bench
    file that only the older release can't read, and then nothing starts that one."""
    flags = {"TEST_DOCTOR_EXIT": found}
    if ends == OUTDATED:
        older = str(sandbox.base / "current")
        flags |= {"REJECT_BENCH": str(sandbox.bench), "REJECTED_BY": older}
    if before:
        done = sandbox.install(before)
        assert done.returncode == 0, done.stderr
        sandbox.log.unlink()
    done = sandbox.install(**flags)
    assert done.returncode == 0, done.stderr
    assert done.stdout.endswith(ends.replace("BIN", str(sandbox.bin)))
    socket = [call for call in sandbox.systemctl_calls() if call != RELOAD]
    assert socket == ([] if ends == OUTDATED else [ENABLE])
    checks = [call for call in sandbox.calls() if call[-1] == "doctor"]
    assert len(checks) == (ends == CHECKED)


def test_install_without_uv_stops_and_says_so(sandbox):
    """L559: with no uv, install.sh stops at once, having changed nothing, and says how
    to get it. It then finds uv where uv's installer puts it, off PATH."""
    tools = sandbox.home / "no uv"
    tools.mkdir()
    (tools / "dirname").symlink_to(shutil.which("dirname"))
    done = sandbox.run(
        "/bin/sh", sandbox.checkout / "deploy/install.sh", PATH=str(tools)
    )
    assert done.returncode != 0
    assert "\n  curl -LsSf https://astral.sh/uv/install.sh | sh\n" in done.stderr
    assert done.stderr.endswith(f"\n  sh {sandbox.checkout}/deploy/install.sh\n")
    assert not sandbox.base.exists()
    assert not sandbox.log.exists()

    sandbox.bin.mkdir(parents=True)
    (sandbox.stubs / "uv").rename(sandbox.bin / "uv")
    done = sandbox.install(PATH=f"{sandbox.stubs}{os.pathsep}{os.defpath}")
    assert done.returncode == 0, done.stderr
    # The check has the shell's own PATH, so it knows which commands need theirs.
    assert done.stdout.endswith(CHECKED)


def test_new_release_reports_invalid_bench_without_completing(sandbox):
    sandbox.bench.parent.mkdir(parents=True)
    sandbox.bench.write_text("invalid bench\n")
    done = sandbox.install(REJECT_BENCH=str(sandbox.bench))
    assert done.returncode != 0
    assert f"simulated invalid bench file: {sandbox.bench}" in done.stderr
    assert UNCHANGED not in done.stderr
    assert not (sandbox.release(FIRST) / "COMPLETE").exists()
    assert not (sandbox.base / "current").is_symlink()
    assert sandbox.systemctl_calls() == []


def test_failed_git_archive_cannot_complete_release(sandbox):
    # git emits a valid tarball and then fails. Extraction success cannot hide that.
    done = sandbox.run(
        "sh",
        "-c",
        '. "$1"; if build_release topic; then exit 0; else exit 1; fi',
        "sh",
        DEPLOY / "lib.sh",
        FAIL_ARCHIVE="yes",
    )
    assert done.returncode != 0
    assert "simulated git archive failure" in done.stderr
    assert not (sandbox.release(FIRST) / "COMPLETE").exists()
    assert not sandbox.log.exists()


def test_hook_builds_then_promotes(hooked):
    done = hooked.push(
        refs=f"{FIRST} {THIRD} refs/tags/v1\n{FIRST} {SECOND} refs/heads/main\n"
    )
    assert done.returncode == 0, done.stderr
    release = hooked.release(SECOND)
    assert (hooked.base / "pending").readlink() == release
    assert (release / "RELEASE").read_text() == SECOND + "\n"
    assert (release / "COMPLETE").is_file()
    assert not hooked.release(THIRD).exists()
    assert hooked.calls()[-1] == ["beamfind", "restart", SECOND]


def test_hook_stages_what_main_points_at_once_it_holds_the_lock(hooked):
    """F18: the push reported SECOND, but while it waited for the deploy lock another
    push moved main to THIRD. Holding the lock, the hook reads main again (the git
    stub answers only then) and stages THIRD, never SECOND."""
    held = (hooked.base / "deploy.lock").open()
    fcntl.flock(held, fcntl.LOCK_EX)
    threading.Timer(0.5, held.close).start()  # another deployment, then done
    done = hooked.push(THIRD, refs=f"{FIRST} {SECOND} refs/heads/main\n")
    assert done.returncode == 0, done.stderr
    assert (hooked.base / "pending").readlink() == hooked.release(THIRD)
    assert not hooked.release(SECOND).exists()
    assert hooked.calls()[-1] == ["beamfind", "restart", THIRD]


def test_hook_stages_nothing_once_main_is_gone(hooked):
    """F18: main was deleted while the push waited for the lock: nothing to stage."""
    done = hooked.push(TEST_NO_MAIN="yes")
    assert done.returncode == 0, done.stderr
    assert "main no longer exists" in done.stderr
    assert hooked.calls() == []
    assert not (hooked.base / "pending").is_symlink()


@pytest.mark.parametrize(
    ("code", "reason"),
    [(3, "supply: output CH1 is on"), (4, "couldn't ask the service")],
)
def test_hook_leaves_pending_when_busy(hooked, code, reason):
    done = hooked.push(TEST_RESTART_EXIT=str(code))
    assert done.returncode == 0, done.stderr
    assert reason in done.stderr
    assert "run `beamfind restart` when idle" in done.stdout + done.stderr
    assert (hooked.base / "current").readlink() == hooked.release(FIRST)
    assert (hooked.base / "pending").readlink() == hooked.release(SECOND)


def test_hook_reports_activation_failure(hooked):
    done = hooked.push(TEST_RESTART_EXIT="5")
    assert done.returncode == 5
    assert "the new release didn't come up" in done.stderr
    assert "when idle" not in done.stdout + done.stderr
    assert (hooked.base / "current").readlink() == hooked.release(FIRST)
    assert (hooked.base / "pending").readlink() == hooked.release(SECOND)


@pytest.mark.parametrize("staged", [False, True])
def test_hook_at_the_current_commit_restarts_nothing(hooked, staged):
    """L538: a push that leaves main at the commit current already runs says so,
    leaves pending alone and restarts nothing."""
    pending = hooked.base / "pending"
    if staged:  # a busy bench left SECOND staged
        done = hooked.push(SECOND, TEST_RESTART_EXIT="3")
        assert done.returncode == 0, done.stderr
        hooked.log.write_text("")
    done = hooked.push(FIRST, refs=f"{SECOND} {FIRST} refs/heads/main\n")
    assert done.returncode == 0, done.stderr
    assert f"release {FIRST} is already current" in done.stdout
    assert all(call[0] != "beamfind" for call in hooked.calls())
    assert (hooked.base / "current").readlink() == hooked.release(FIRST)
    if staged:
        assert pending.readlink() == hooked.release(SECOND)
        assert f"pending still names {hooked.release(SECOND)}" in done.stdout
    else:
        assert not pending.is_symlink()


def test_hook_ignores_other_refs_and_main_deletion(hooked):
    done = hooked.push(
        refs=f"{FIRST} {SECOND} refs/heads/topic\n{FIRST} {'0' * 40} refs/heads/main\n"
    )
    assert done.returncode == 0, done.stderr
    assert hooked.calls() == []
    assert not (hooked.base / "pending").is_symlink()


def test_hook_does_not_stage_or_restart_on_build_failure(hooked):
    done = hooked.push()
    assert done.returncode == 0, done.stderr
    hooked.log.unlink()
    done = hooked.push(THIRD, FAIL_BRIDGE="yes")
    assert done.returncode != 0
    assert "simulated bridge smoke failure" in done.stderr
    assert not (hooked.release(THIRD) / "COMPLETE").is_file()
    assert (hooked.base / "current").readlink() == hooked.release(FIRST)
    assert (hooked.base / "pending").readlink() == hooked.release(SECOND)
    assert all(call[0] != "beamfind" for call in hooked.calls())


def test_hook_is_posix_and_executable(sandbox):
    done = sandbox.run("sh", "-n", HOOK)
    assert done.returncode == 0, done.stderr
    assert HOOK.stat().st_mode & 0o111 == 0o111


def test_concurrent_pushes_serialize(hooked):
    gate = hooked.home / "finish-first-build"
    second_waiting = hooked.home / "second-flock-attempt"
    flock = shutil.which("flock") or hooked.stubs / "flock"
    real_flock = hooked.stubs / "real-flock"
    shutil.copyfile(flock, real_flock)
    real_flock.chmod(0o755)
    write_executable(
        hooked.stubs / "flock",
        "#!/bin/sh\n"
        'if [ -n "${TEST_FLOCK_ATTEMPT:-}" ]; then touch "$TEST_FLOCK_ATTEMPT"; fi\n'
        f'exec {shlex.quote(str(real_flock))} "$@"\n',
    )

    def wait_for(predicate, result):
        deadline = time.monotonic() + 5
        while not predicate():
            if result.done():
                done = result.result()
                pytest.fail(f"hook exited early ({done.returncode}): {done.stderr}")
            assert time.monotonic() < deadline, "hook did not reach its test checkpoint"
            time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(hooked.push, SECOND, TEST_UV_GATE=str(gate))
        try:
            wait_for(lambda: bool(hooked.calls()), first)
            with (
                (hooked.base / "deploy.lock").open("rb") as lock,
                pytest.raises(BlockingIOError),
            ):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            second = pool.submit(
                hooked.push, THIRD, TEST_FLOCK_ATTEMPT=str(second_waiting)
            )
            wait_for(second_waiting.exists, second)
        finally:
            gate.touch()
        for result in (first, second):
            done = result.result()
            assert done.returncode == 0, done.stderr

    calls = [call for call in hooked.calls() if call[0] != "beamfind"]
    assert [call[0] for call in calls] == [
        "uv",
        str(hooked.release(SECOND) / ".venv/bin/beamfindd"),
        str(hooked.release(SECOND) / ".venv/bin/python"),
        "uv",
        str(hooked.release(THIRD) / ".venv/bin/beamfindd"),
        str(hooked.release(THIRD) / ".venv/bin/python"),
    ]
    assert (hooked.base / "pending").readlink() == hooked.release(THIRD)


def test_install_writes_the_hook_with_uv_path(hooked):
    assert hooked.hook.stat().st_mode & 0o777 == 0o755
    # The receive environment omits the directory used to find uv during install.
    done = hooked.push()
    assert done.returncode == 0, done.stderr
    assert hooked.calls()[0][-2:] == [str(hooked.release(SECOND)), "only-managed"]
