"""Tests for per-conversation permission modes (roadmap 1.3)."""

from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from src.bot.utils.permission_mode import (
    PERMISSION_MODE_STATE_KEY,
    available_modes,
    get_permission_mode,
    parse_mode,
    restore_permission_mode,
    run_modes,
    set_permission_mode,
    stored_permission_mode,
)
from src.config import create_test_config


def _context(user_data=None):
    context = MagicMock()
    context.user_data = {} if user_data is None else user_data
    return context


@pytest.fixture
def settings(tmp_path):
    return create_test_config(approved_directory=str(tmp_path))


@pytest.fixture
def open_settings(tmp_path):
    return create_test_config(
        approved_directory=str(tmp_path), disable_tool_validation=True
    )


@pytest.mark.parametrize(
    "typed, mode",
    [
        ("default", "default"),
        ("acceptEdits", "acceptEdits"),
        ("ACCEPTEDITS", "acceptEdits"),
        ("accept", "acceptEdits"),
        ("edits", "acceptEdits"),
        (" plan ", "plan"),
        ("auto", "auto"),
        ("bypass", "bypass"),
        ("bypassPermissions", "bypass"),
        ("dontAsk", None),
        ("", None),
    ],
)
def test_parse_mode(typed, mode):
    assert parse_mode(typed) == mode


def test_auto_and_bypass_need_tool_validation_off(settings, open_settings):
    assert available_modes(settings) == ("default", "acceptEdits", "plan")
    assert available_modes(open_settings) == (
        "default",
        "acceptEdits",
        "plan",
        "auto",
        "bypass",
    )


def test_get_falls_back_to_the_configured_default(tmp_path):
    settings = create_test_config(
        approved_directory=str(tmp_path), default_permission_mode="acceptEdits"
    )
    assert get_permission_mode(_context(), settings) == "acceptEdits"

    context = _context()
    set_permission_mode(context, "plan")
    assert get_permission_mode(context, settings) == "plan"


def test_stored_mode_no_longer_offered_falls_back(settings):
    """A bypass picked while validation was off does not survive turning it on."""
    context = _context({PERMISSION_MODE_STATE_KEY: "bypass"})
    assert get_permission_mode(context, settings) == "default"


def test_get_ignores_garbage(settings):
    context = _context({PERMISSION_MODE_STATE_KEY: "nonsense"})
    assert get_permission_mode(context, settings) == "default"


def test_get_without_user_data(settings):
    context = MagicMock()
    context.user_data = None
    assert get_permission_mode(context, settings) == "default"


def test_topic_state_round_trip():
    context = _context()
    assert stored_permission_mode(context) is None

    restore_permission_mode(context, "acceptEdits")
    assert stored_permission_mode(context) == "acceptEdits"

    # A topic with no stored mode clears the previous topic's choice
    restore_permission_mode(context, None)
    assert stored_permission_mode(context) is None
    restore_permission_mode(context, "garbage")
    assert PERMISSION_MODE_STATE_KEY not in context.user_data


class TestRunModes:
    def test_default(self):
        modes = run_modes("default")
        assert modes.permission_mode is None
        assert modes.accept_edits is False
        assert modes.plan_approved_mode == "default"

    def test_accept_edits_is_done_by_the_bot_not_the_cli(self):
        modes = run_modes("acceptEdits")
        assert modes.permission_mode is None
        assert modes.accept_edits is True
        assert modes.plan_approved_mode == "default"

    def test_plan(self):
        modes = run_modes("plan")
        assert modes.permission_mode == "plan"
        assert modes.plan_approved_mode == "default"

    @pytest.mark.parametrize(
        "mode, cli", [("auto", "auto"), ("bypass", "bypassPermissions")]
    )
    def test_unchecked_modes_map_to_the_cli(self, mode, cli):
        modes = run_modes(mode)
        assert modes.permission_mode == cli
        assert modes.plan_approved_mode == cli

    @pytest.mark.parametrize(
        "mode, accept, after",
        [
            ("default", False, "default"),
            ("acceptEdits", True, "default"),
            ("plan", False, "default"),
            ("bypass", False, "bypassPermissions"),
        ],
    )
    def test_plan_first_plans_then_returns_to_the_mode(self, mode, accept, after):
        modes = run_modes(mode, plan_first=True)
        assert modes.permission_mode == "plan"
        assert modes.accept_edits is accept
        assert modes.plan_approved_mode == after


class TestDefaultPermissionModeSetting:
    @pytest.mark.parametrize("mode", ["auto", "bypass"])
    def test_unchecked_default_needs_validation_off(self, tmp_path, mode):
        with pytest.raises(ValidationError, match="disable_tool_validation"):
            create_test_config(
                approved_directory=str(tmp_path), default_permission_mode=mode
            )

    def test_unchecked_default_allowed_with_validation_off(self, tmp_path):
        settings = create_test_config(
            approved_directory=str(tmp_path),
            default_permission_mode="bypass",
            disable_tool_validation=True,
        )
        assert settings.default_permission_mode == "bypass"

    def test_defaults_to_default(self, settings):
        assert settings.default_permission_mode == "default"
