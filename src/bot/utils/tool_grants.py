"""Grants from the "Allow for this session" approval button (roadmap 1.4).

A grant lets later calls skip the Telegram Allow/Deny prompt for the rest of
the Claude session. Grants are kept on the bot side and checked inside the
approval callback, *not* handed to the CLI as ``PermissionUpdate`` allow
rules: a CLI allow rule pre-approves the tool, so its later calls would never
reach ``can_use_tool`` and would skip the ``APPROVED_DIRECTORY`` path and Bash
boundary checks too. The approval callback only runs after those checks pass,
so a grant removes the prompt and nothing else.

Rules:

- Non-shell tools are granted by name (``Write``), covering every later call
  of that tool.
- Shell tools are granted by the command's first word (``Bash(git:*)``), and
  only for simple commands: a command containing shell operators never
  matches a grant and is prompted for. Wrappers that run
  another command (``sudo``, ``sh``, ``env``, ``xargs``...) are never offered,
  since a grant for them would cover any command.
"""

import os
import re
import shlex
from typing import AbstractSet, Any, Dict, Optional

from ...claude.sdk_integration import BASH_TOOLS

# Characters that chain, substitute, redirect or group commands. A command
# containing any of them is not a single simple command, so a prefix grant
# could not describe what it runs. Matching is deliberately coarse: an
# operator inside quotes ("fix; done") also disqualifies, which only costs a
# prompt.
_SHELL_META = re.compile(r"[;&|`$<>(){}\\\n\r]")

# Commands whose job is to run another command. A grant for one of these
# would cover anything.
_COMMAND_WRAPPERS = frozenset(
    {
        ".",
        "bash",
        "builtin",
        "command",
        "dash",
        "doas",
        "env",
        "eval",
        "exec",
        "fish",
        "ksh",
        "nice",
        "nohup",
        "sh",
        "source",
        "su",
        "sudo",
        "time",
        "timeout",
        "watch",
        "xargs",
        "zsh",
    }
)


def _bash_prefix(command: str) -> Optional[str]:
    """Return the first word of a simple shell command, or None."""
    if _SHELL_META.search(command):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens:
        return None
    head = tokens[0]
    if "=" in head or os.path.basename(head) in _COMMAND_WRAPPERS:
        return None
    return head


def grant_rule(tool_name: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """Return the rule an "allow for this session" click on this call grants.

    None means the call cannot be granted for the session (a compound or
    wrapped shell command); the prompt then offers Allow/Deny only.
    """
    if tool_name not in BASH_TOOLS:
        return tool_name
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    prefix = _bash_prefix(command)
    if prefix is None:
        return None
    return f"{tool_name}({prefix}:*)"


def is_granted(
    grants: AbstractSet[str], tool_name: str, tool_input: Dict[str, Any]
) -> bool:
    """Return True if a session grant covers this call."""
    rule = grant_rule(tool_name, tool_input)
    return rule is not None and rule in grants


_LABEL_MAX = 32


def describe_rule(rule: str) -> str:
    """Short human label for a rule: ``Write`` or ``git …``."""
    match = re.fullmatch(r"[^(]+\((.+):\*\)", rule)
    label = match.group(1) if match else rule
    if len(label) > _LABEL_MAX:
        label = "…" + label[-(_LABEL_MAX - 1) :]
    return f"{label} …" if match else label
