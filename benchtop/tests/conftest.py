import shutil
import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def short_path():
    """A folder for a Unix socket, whose path macOS keeps under 104 bytes."""
    folder = Path(tempfile.mkdtemp(prefix="bt-", dir="/tmp"))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)
