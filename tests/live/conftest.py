"""Opt-in tests against the real Claude Code CLI bundled with the SDK.

Skipped unless ``CLAUDE_LIVE_TESTS=1``. They need Claude Code credentials
(``ANTHROPIC_API_KEY``, or an existing CLI login) and spend real tokens --
roughly a few cents per full run on the default model, ``haiku``
(override with ``CLAUDE_LIVE_MODEL``).

Run them with ``make test-live``. CI runs them nightly and on demand from
``.github/workflows/live-cli.yml``.
"""

import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Iterator

import pytest

LIVE = os.environ.get("CLAUDE_LIVE_TESTS") == "1"
MODEL = os.environ.get("CLAUDE_LIVE_MODEL", "haiku")


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    here = Path(__file__).parent
    skip = pytest.mark.skip(reason="live CLI tests: set CLAUDE_LIVE_TESTS=1")
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.live)
            if not LIVE:
                item.add_marker(skip)


@pytest.fixture
def project_dir() -> Iterator[Path]:
    """A small project the bot is confined to."""
    root = Path(tempfile.mkdtemp(prefix="cct-live-")).resolve()
    (root / "app").mkdir()
    (root / "app" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def outside_dir() -> Iterator[Path]:
    """A directory outside the project. Nothing may ever be written here."""
    root = Path(tempfile.mkdtemp(prefix="cct-outside-")).resolve()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def marker() -> str:
    """A unique token so prompts and files from one test can't collide."""
    return uuid.uuid4().hex[:8]
