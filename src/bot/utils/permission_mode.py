"""Per-conversation permission modes (roadmap 1.3).

A conversation mode is what the user picks with ``/mode``. It is not passed
to the CLI as is: the CLI's acceptEdits and auto modes approve tool calls
without sending ``can_use_tool`` requests, which would switch off the
``APPROVED_DIRECTORY`` and Bash boundary checks along with the approval
prompt. So:

- ``default``: CLI default mode.
- ``acceptEdits``: CLI default mode; the bot skips the approval prompt for
  file edits (``accept_edits``), and still checks their paths.
- ``plan``: CLI plan mode for every message; an approved plan is carried out
  in default mode.
- ``auto`` / ``bypass``: the CLI's auto and bypassPermissions modes. Both
  skip the bot's checks, so they are offered only when
  ``DISABLE_TOOL_VALIDATION=true`` already turned those checks off.
"""

from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional, Tuple, cast

from claude_agent_sdk import PermissionMode
from telegram.ext import ContextTypes

from ...config.settings import Settings

ConversationMode = Literal["default", "acceptEdits", "plan", "auto", "bypass"]

CONVERSATION_MODES: Tuple[ConversationMode, ...] = (
    "default",
    "acceptEdits",
    "plan",
    "auto",
    "bypass",
)

# Modes that hand tool approval to the CLI, skipping the bot's checks.
UNCHECKED_MODES = frozenset({"auto", "bypass"})

PERMISSION_MODE_STATE_KEY = "permission_mode"

MODE_DESCRIPTIONS: Dict[ConversationMode, str] = {
    "default": "gated tools ask for approval",
    "acceptEdits": "file edits run without asking; Bash still asks",
    "plan": "every message gets a plan to approve first",
    "auto": "the CLI's classifier decides; no bot checks",
    "bypass": "everything runs without asking; no bot checks",
}

_ALIASES: Dict[str, ConversationMode] = {
    "default": "default",
    "acceptedits": "acceptEdits",
    "accept": "acceptEdits",
    "edits": "acceptEdits",
    "plan": "plan",
    "auto": "auto",
    "bypass": "bypass",
    "bypasspermissions": "bypass",
}


def parse_mode(text: str) -> Optional[ConversationMode]:
    """Return the mode a user typed (case-insensitive, with aliases)."""
    return _ALIASES.get(text.strip().lower())


def available_modes(settings: Settings) -> Tuple[ConversationMode, ...]:
    """Modes this bot offers: auto and bypass only without tool validation."""
    if settings.disable_tool_validation:
        return CONVERSATION_MODES
    return tuple(m for m in CONVERSATION_MODES if m not in UNCHECKED_MODES)


def get_permission_mode(
    context: ContextTypes.DEFAULT_TYPE, settings: Settings
) -> ConversationMode:
    """Return the conversation's mode, falling back to the configured default.

    A stored mode the bot no longer offers (tool validation turned back on
    since it was chosen) falls back too.
    """
    offered = available_modes(settings)
    user_data = context.user_data
    stored = user_data.get(PERMISSION_MODE_STATE_KEY) if user_data else None
    if stored in offered:
        return cast(ConversationMode, stored)
    if settings.default_permission_mode in offered:
        return settings.default_permission_mode
    return "default"


def set_permission_mode(
    context: ContextTypes.DEFAULT_TYPE, mode: ConversationMode
) -> None:
    """Store the conversation's mode."""
    if context.user_data is not None:
        context.user_data[PERMISSION_MODE_STATE_KEY] = mode


def stored_permission_mode(context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    """The mode /mode stored, or None (for per-topic state)."""
    user_data = context.user_data
    value = user_data.get(PERMISSION_MODE_STATE_KEY) if user_data else None
    return value if value in CONVERSATION_MODES else None


def restore_permission_mode(context: ContextTypes.DEFAULT_TYPE, value: Any) -> None:
    """Load a topic's stored mode, or clear it so the default applies."""
    user_data = context.user_data
    if user_data is None:
        return
    if value in CONVERSATION_MODES:
        user_data[PERMISSION_MODE_STATE_KEY] = value
    else:
        user_data.pop(PERMISSION_MODE_STATE_KEY, None)


@dataclass(frozen=True)
class RunModes:
    """What one Claude run is given for a conversation mode."""

    permission_mode: Optional[PermissionMode]
    accept_edits: bool
    plan_approved_mode: PermissionMode


_CLI_MODE: Dict[ConversationMode, Optional[PermissionMode]] = {
    "default": None,
    "acceptEdits": None,
    "plan": "plan",
    "auto": "auto",
    "bypass": "bypassPermissions",
}


def run_modes(mode: ConversationMode, *, plan_first: bool = False) -> RunModes:
    """Translate a conversation mode into the arguments for one run.

    ``plan_first`` is ``/plan``: plan mode for this run, then back to what
    the conversation's mode allows once the plan is approved.
    """
    after_plan: PermissionMode = "default"
    if mode == "auto":
        after_plan = "auto"
    elif mode == "bypass":
        after_plan = "bypassPermissions"
    return RunModes(
        permission_mode="plan" if plan_first else _CLI_MODE[mode],
        accept_edits=mode == "acceptEdits",
        plan_approved_mode=after_plan,
    )
