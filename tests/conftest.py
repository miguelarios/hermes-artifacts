import shutil
import subprocess
from pathlib import Path

import pytest

from hermes_artifacts.config import load
from hermes_artifacts.library import Library

TOOLS = ("pandoc", "convert", "ffmpeg", "pdftoppm")


def pytest_collection_modifyitems(config, items):
    missing = [t for t in TOOLS if not shutil.which(t)]
    if missing:
        raise pytest.UsageError(f"install the render tools first, missing: {', '.join(missing)}")


@pytest.fixture
def library(tmp_path) -> Library:
    return Library(
        load(
            {
                "APP_ORIGIN": "https://artifacts.example.com",
                "CONTENT_ORIGIN": "https://content.example.net",
                "OWNER_LOGIN": "owner@example.com",
                "INTERNAL_CIDRS": "100.64.0.0/10",
                "DATA_DIR": str(tmp_path / "data"),
            }
        )
    )


@pytest.fixture
def src(tmp_path) -> Path:
    d = tmp_path / "src"
    d.mkdir()
    return d


@pytest.fixture
def make():
    """Generate small real media files."""

    def run(*cmd):
        subprocess.run([str(c) for c in cmd], check=True, capture_output=True)

    return run
