"""Regression tests for how the suite distributes work."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree


def test_parallel_repeats_every_requested_item(tmp_path):
    # Count actual executions. Collection alone showed both copies even when
    # loadgroup silently ran only one of them.
    def executions(workers):
        report = tmp_path / f"{workers}.xml"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                str(workers),
                f"--basetemp={tmp_path / 'nested'}",
                "-o",
                f"cache_dir={tmp_path / 'cache'}",
                f"--junitxml={report}",
                "--keep-duplicates",
                "tests/test_smoke.py",
                "tests/catalog/test_index.py",
                "tests/catalog/test_index.py",
            ],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTEST_ADDOPTS": ""},
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return Counter(
            (case.attrib["classname"], case.attrib["name"])
            for case in ElementTree.parse(report).iter("testcase")
        )

    serial = executions(0)
    assert set(serial.values()) == {1, 2}
    assert executions(2) == serial
