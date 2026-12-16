"""Regression tests for how the suite distributes work."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

import pytest


def run_pytest(tmp_path, *args):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"--basetemp={tmp_path / 'nested'}",
            "-o",
            f"cache_dir={tmp_path / 'cache'}",
            *args,
        ],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTEST_ADDOPTS": ""},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_parallel_repeats_every_requested_item(tmp_path):
    # Count actual executions. Collection alone showed both copies even when
    # loadgroup silently ran only one of them.
    def executions(workers):
        report = tmp_path / f"{workers}.xml"
        result = run_pytest(
            tmp_path,
            "-n",
            str(workers),
            f"--junitxml={report}",
            "--keep-duplicates",
            "tests/test_smoke.py",
            "tests/catalog/test_index.py",
            "tests/catalog/test_index.py",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return Counter(
            (case.attrib["classname"], case.attrib["name"])
            for case in ElementTree.parse(report).iter("testcase")
        )

    serial = executions(0)
    assert set(serial.values()) == {1, 2}
    assert executions(2) == serial


def test_stepwise_runs_an_earlier_failure_when_the_selection_grows(
    tmp_path, monkeypatch
):
    # Exercise the real worker-count hook with a private failing selection.
    (tmp_path / "conftest.py").symlink_to(Path(__file__).with_name("conftest.py"))
    cases = tmp_path / "test_selection.py"
    cases.write_text(
        "import os\n"
        "def test_earlier():\n"
        "    assert False\n"
        "def test_last():\n"
        "    assert os.getenv('LAST_FIXED')\n"
    )

    def resume(mode, *options):
        root = tmp_path / mode
        root.mkdir()
        args = ("-c", "pyproject.toml", "--sw", *options)
        monkeypatch.delenv("LAST_FIXED", raising=False)
        first = run_pytest(root, *args, f"{cases}::test_last")
        assert first.returncode != 0, first.stdout + first.stderr
        assert "FAILED" in first.stdout and "::test_last" in first.stdout, first.stdout
        monkeypatch.setenv("LAST_FIXED", "1")
        return run_pytest(root, *args, str(cases))

    serial = resume("serial", "-n", "0")
    assert serial.returncode == pytest.ExitCode.INTERRUPTED, serial.stdout
    assert "::test_earlier" in serial.stdout
    default = resume("default")
    assert default.returncode == serial.returncode, default.stdout + default.stderr
    assert "::test_earlier" in default.stdout
