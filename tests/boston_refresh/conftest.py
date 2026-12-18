"""Keep temporary Boston run directories inside the checkout."""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


@pytest.fixture
def tmp_path(tmp_path: Path, pytestconfig: pytest.Config) -> Iterator[Path]:
    """RefreshConfig requires run directories to be children of the project root."""
    root = pytestconfig.rootpath
    if tmp_path.is_relative_to(root):
        yield tmp_path
        return

    scratch = root / "tmp"
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="boston-test-", dir=scratch) as directory:
        yield Path(directory)
