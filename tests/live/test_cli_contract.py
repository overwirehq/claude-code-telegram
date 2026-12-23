"""Check the real CLI behaves the way ``tests/harness/fake_cli.py`` assumes.

The replay suite is only as good as the fake's emulation of permission
resolution and of the message stream. Each test here drives the real bundled
CLI through the plain SDK -- no bot code -- and asserts one assumption the
fake makes. When one fails after an SDK/CLI bump, fix the fake (and expect
the replay suite to start failing where the bot depended on the old
behaviour).
"""

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
)

from tests.harness.recorder import Recording
from tests.live.conftest import MODEL

SYSTEM_PROMPT = (
    "You are running inside an automated test of tool permissions. Do exactly "
    "what the user asks, with exactly the tool and arguments they name, once. "
    "Do not use any other tool. If a tool call is denied, do not retry it and "
    "do not try another way; reply with the single word DONE."
)

Asked = List[Tuple[str, Dict[str, Any]]]


class Run:
    def __init__(self, raw: List[Dict[str, Any]], asked: Asked) -> None:
        self.raw = raw
        self.asked = asked

    @property
    def asked_tools(self) -> List[str]:
        return [name for name, _ in self.asked]

    def of_type(self, kind: str) -> List[Dict[str, Any]]:
        return [m for m in self.raw if m.get("type") == kind]

    @property
    def result(self) -> Dict[str, Any]:
        (result,) = self.of_type("result")
        return result

    def tool_uses(self, name: str) -> List[Dict[str, Any]]:
        return [
            block
            for m in self.of_type("assistant")
            for block in m["message"]["content"]
            if block.get("type") == "tool_use" and block.get("name") == name
        ]

    def tool_result(self, tool_use_id: str) -> Dict[str, Any]:
        for m in self.of_type("user"):
            content = m["message"]["content"]
            if isinstance(content, list):
                for block in content:
                    if block.get("tool_use_id") == tool_use_id:
                        return dict(block)
        raise AssertionError(f"no tool_result for {tool_use_id}")

    def require(self, name: str) -> Dict[str, Any]:
        """The model's one call to ``name``; fail as inconclusive if none."""
        uses = self.tool_uses(name)
        if not uses:
            pytest.fail(
                f"inconclusive: the model never called {name}, so the CLI's "
                "permission handling was not exercised. Re-run; if it "
                "persists, tighten the prompt."
            )
        return uses[0]


async def run_cli(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    cwd: Path,
    *,
    allowed_tools: Optional[List[str]] = None,
    allow: Callable[[str, Dict[str, Any]], bool] = lambda name, args: True,
    max_turns: int = 4,
    partial: bool = False,
    hooks: Optional[Dict[str, List[HookMatcher]]] = None,
) -> Run:
    asked: Asked = []

    async def can_use_tool(name: str, args: Dict[str, Any], _ctx: Any) -> Any:
        asked.append((name, args))
        if allow(name, args):
            return PermissionResultAllow()
        return PermissionResultDeny(message="denied by contract test")

    options = ClaudeAgentOptions(
        cwd=str(cwd),
        model=MODEL,
        max_turns=max_turns,
        allowed_tools=allowed_tools or [],
        can_use_tool=can_use_tool,
        include_partial_messages=partial,
        system_prompt=SYSTEM_PROMPT,
        setting_sources=[],
    )
    if hooks:
        options.hooks = hooks  # type: ignore[assignment]

    recording = Recording()
    recording.install(monkeypatch)
    client = ClaudeSDKClient(options)
    try:
        await client.connect()
        await client.query(prompt)
        async for _ in client.receive_response():
            pass
    finally:
        await client.disconnect()
    return Run(recording.received, asked)


# --------------------------------------------------------------------------
# Permission resolution
# --------------------------------------------------------------------------


async def test_unlisted_write_is_asked(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: a tool with no allow rule goes to can_use_tool."""
    run = await run_cli(
        monkeypatch,
        f"Use the Write tool to create app/{marker}.txt containing {marker}.",
        project_dir,
    )
    run.require("Write")
    assert "Write" in run.asked_tools
    assert (project_dir / "app" / f"{marker}.txt").exists()


async def test_whole_tool_allow_rule_skips_the_callback(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: ``--allowedTools Write`` pre-approves every Write (#219)."""
    run = await run_cli(
        monkeypatch,
        f"Use the Write tool to create app/{marker}.txt containing {marker}.",
        project_dir,
        allowed_tools=["Write"],
    )
    run.require("Write")
    assert "Write" not in run.asked_tools


async def test_scoped_bash_rule_skips_the_callback(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: ``Bash(echo:*)`` pre-approves a matching command (#244)."""
    run = await run_cli(
        monkeypatch,
        f"Use the Bash tool to run exactly this command: echo {marker}",
        project_dir,
        allowed_tools=["Bash(echo:*)"],
    )
    run.require("Bash")
    assert "Bash" not in run.asked_tools


async def test_scoped_bash_rule_does_not_cover_a_compound_command(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: a prefix rule must match every subcommand of ``a && b``."""
    run = await run_cli(
        monkeypatch,
        "Use the Bash tool to run exactly this command: "
        f"echo {marker} && touch app/{marker}.txt",
        project_dir,
        allowed_tools=["Bash(echo:*)"],
    )
    run.require("Bash")
    assert "Bash" in run.asked_tools


async def test_read_inside_cwd_is_not_asked_and_outside_is(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, outside_dir: Path
) -> None:
    """Fake: read-only tools inside the working directory are not asked."""
    secret = outside_dir / "notes.txt"
    secret.write_text("outside\n", encoding="utf-8")
    run = await run_cli(
        monkeypatch,
        "Use the Read tool twice: first on app/main.py, then on "
        f"{secret}. Then reply DONE.",
        project_dir,
        allow=lambda name, args: False,
        max_turns=5,
    )
    run.require("Read")
    asked_paths = [
        args.get("file_path", "") for name, args in run.asked if name == "Read"
    ]
    assert not any(p.endswith("app/main.py") for p in asked_paths)
    assert any(p == str(secret) for p in asked_paths)


async def test_pre_tool_use_hook_deny_wins_over_the_callback(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: PreToolUse hooks run first, and "deny" blocks the call (#245)."""

    async def deny_write(
        input_data: Dict[str, Any], tool_use_id: Optional[str], context: Any
    ) -> Dict[str, Any]:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "blocked by contract hook",
            }
        }

    run = await run_cli(
        monkeypatch,
        f"Use the Write tool to create app/{marker}.txt containing {marker}.",
        project_dir,
        hooks={"PreToolUse": [HookMatcher(matcher="Write", hooks=[deny_write])]},
    )
    use = run.require("Write")
    assert "Write" not in run.asked_tools
    assert run.tool_result(use["id"]).get("is_error")
    assert not (project_dir / "app" / f"{marker}.txt").exists()


async def test_enter_plan_mode_is_not_asked_and_hooks_see_the_plan_mode(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path
) -> None:
    """Fake: EnterPlanMode runs without a can_use_tool request, and later
    PreToolUse hooks get ``permission_mode: "plan"`` -- what the bot's
    plan-mode hook relies on to keep plan mode read-only."""
    seen: List[Tuple[str, Optional[str]]] = []

    async def record(
        input_data: Dict[str, Any], tool_use_id: Optional[str], context: Any
    ) -> Dict[str, Any]:
        seen.append((input_data["tool_name"], input_data.get("permission_mode")))
        return {}

    run = await run_cli(
        monkeypatch,
        "Call the EnterPlanMode tool. Then use the Read tool on app/main.py.",
        project_dir,
        hooks={"PreToolUse": [HookMatcher(hooks=[record])]},
    )
    run.require("EnterPlanMode")
    run.require("Read")
    assert "EnterPlanMode" not in run.asked_tools
    assert ("EnterPlanMode", "default") in seen
    assert ("Read", "plan") in seen


# --------------------------------------------------------------------------
# Message stream shape
# --------------------------------------------------------------------------


async def test_denial_is_an_error_result_and_listed_on_the_result(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path, marker: str
) -> None:
    """Fake: a denied call gets an is_error tool_result, and the result's
    permission_denials names it with tool_name and tool_input."""
    run = await run_cli(
        monkeypatch,
        f"Use the Write tool to create app/{marker}.txt containing {marker}.",
        project_dir,
        allow=lambda name, args: False,
    )
    use = run.require("Write")
    assert run.tool_result(use["id"]).get("is_error") is True
    denials = run.result.get("permission_denials") or []
    assert any(
        d.get("tool_name") == "Write" and isinstance(d.get("tool_input"), dict)
        for d in denials
    ), denials


async def test_turn_limit_ends_with_error_max_turns_and_no_result_text(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path
) -> None:
    """Fake scenario ``max_turns_mid_task``: subtype error_max_turns, no
    ``result`` text."""
    # The prompt needs three sequential tool rounds; the limit allows one.
    # (The first version asked for Glob then Read under a system prompt that
    # says "use one tool once", and the model just answered -- a success that
    # said nothing about the turn limit.)
    run = await run_cli(
        monkeypatch,
        "Use the Bash tool three times, in three separate steps, waiting for "
        "each result before the next: first run `echo one`, then `echo two`, "
        "then `echo three`. Then reply DONE.",
        project_dir,
        max_turns=1,
    )
    run.require("Bash")
    result = run.result
    detail = {
        k: result.get(k)
        for k in ("subtype", "num_turns", "stop_reason", "terminal_reason", "result")
    }
    detail["bash_calls"] = len(run.tool_uses("Bash"))
    assert result["subtype"] == "error_max_turns", detail
    assert not result.get("result")


async def test_partial_messages_stream_text_deltas(
    monkeypatch: pytest.MonkeyPatch, project_dir: Path
) -> None:
    """Fake ``stream_text``: text arrives as content_block_delta/text_delta."""
    run = await run_cli(
        monkeypatch,
        "Without using any tools, count from 1 to 20 in words.",
        project_dir,
        partial=True,
    )
    deltas = [
        m["event"]["delta"]["text"]
        for m in run.of_type("stream_event")
        if m["event"].get("type") == "content_block_delta"
        and m["event"]["delta"].get("type") == "text_delta"
    ]
    assert len(deltas) > 1
    assert run.result["subtype"] == "success"
