"""The kernel's log lines about one USB device and its hub (Design 13).

A USB fault comes with what the kernel said about it: resets, disconnects, and the
hub disabling or failing to enable the device's port. Those lines name the device by
its USB path (``1-8.4``), its interfaces (``1-8.4:1.0``), its hub port
(``1-8-port4``) and its hub (``1-8``), so ``is_on_path`` and ``is_hub_line`` pick them
out of ``journalctl -k``. The service's user should be able to read the kernel log
with ``journalctl -k``: depending on the distribution, through membership of
``wheel``, ``adm`` or ``systemd-journal``. Without it, a fault is reported with a
note that the kernel log couldn't be read.
"""

import math
import subprocess
from collections.abc import Callable

from beamfind.transports.discovery import hub_path, is_hub_line, is_on_path

# The most lines kept: the newest, nearest the fault.
MAX_LINES = 20
# How long journalctl may take before the lines are given up on.
JOURNALCTL_TIMEOUT_S = 5.0


def _journalctl(argv: list[str]) -> str:
    """Run ``argv`` and return its output; raise if it fails or takes too long."""
    done = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=JOURNALCTL_TIMEOUT_S,
        check=False,
    )
    if done.returncode != 0:
        detail = done.stderr.strip() or "no message"
        raise OSError(f"{argv[0]} exited with status {done.returncode}: {detail}")
    return done.stdout


def kernel_lines(
    usb_path: str,
    since_epoch: float,
    run: Callable[[list[str]], str] = _journalctl,
) -> list[str]:
    """The kernel's lines since ``since_epoch`` (wall time) about the device at
    ``usb_path`` or its hub: at most ``MAX_LINES``, the newest. A journal that can't
    be read gives one line saying so."""
    argv = [
        "journalctl",
        "-k",
        "--since",
        f"@{math.floor(since_epoch)}",  # whole seconds, rounded down: never later
        "-o",
        "short-iso",
        "--no-pager",
    ]
    try:
        text = run(argv)
    except Exception as e:  # noqa: BLE001 - reported as the one line
        command = " ".join(argv)
        return [f"the kernel log couldn't be read ({command}): {type(e).__name__}: {e}"]
    hub = hub_path(usb_path)  # None for a device on a root port
    kept = [
        line
        for line in text.splitlines()
        if is_on_path(line, usb_path) or (hub is not None and is_hub_line(line, hub))
    ]
    return kept[-MAX_LINES:]
