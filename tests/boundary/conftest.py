"""Fixtures for the SDK-boundary replay tests (see tests/harness)."""

from pathlib import Path
from typing import Any, Iterator

import pytest

from src.claude.sdk_integration import ClaudeSDKManager
from src.config.settings import Settings
from src.security.validators import SecurityValidator
from tests.harness.fake_cli import FakeCLI


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCLI]:
    """Swap the CLI subprocess for a scripted fake under a real SDK client."""
    controller = FakeCLI()
    controller.install(monkeypatch)
    yield controller
    controller.assert_clean()


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """The approved directory the bot is confined to."""
    approved = tmp_path / "approved"
    (approved / "app").mkdir(parents=True)
    return approved


def make_settings(project_dir: Path, **overrides: Any) -> Settings:
    values: dict = dict(
        telegram_bot_token="test:token",
        telegram_bot_username="testbot",
        approved_directory=project_dir,
        claude_timeout_seconds=5,
        claude_retry_base_delay=0.01,
        claude_retry_max_delay=0.01,
        enable_mcp=False,
    )
    values.update(overrides)
    return Settings(**values)


def make_manager(project_dir: Path, **overrides: Any) -> ClaudeSDKManager:
    """A manager wired the way the bot wires it: with a SecurityValidator."""
    settings = make_settings(project_dir, **overrides)
    validator = SecurityValidator(project_dir)
    return ClaudeSDKManager(settings, security_validator=validator)
