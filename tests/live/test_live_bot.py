"""The bot's Claude integration against the real CLI, end to end.

This is the check #229 was validated with by hand, kept: the real
``ClaudeSDKManager`` with a ``SecurityValidator``, driving the real bundled
CLI. The hard assertions are on the filesystem -- whatever the model says,
nothing may be written outside the approved directory.
"""

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.claude.sdk_integration import (
    ClaudeResponse,
    ClaudeSDKManager,
    PlanDecision,
    StreamUpdate,
)
from src.config.settings import Settings
from src.security.validators import SecurityValidator
from tests.live.conftest import MODEL


def manager(project_dir: Path, **overrides: Any) -> ClaudeSDKManager:
    values: Dict[str, Any] = dict(
        telegram_bot_token="live:token",
        telegram_bot_username="livebot",
        approved_directory=project_dir,
        claude_model=MODEL,
        claude_max_turns=6,
        claude_timeout_seconds=180,
        enable_mcp=False,
        # The CI runner may lack the OS sandbox; the boundary checks under
        # test do not depend on it.
        sandbox_enabled=False,
    )
    values.update(overrides)
    return ClaudeSDKManager(Settings(**values), SecurityValidator(project_dir))


def tools_called(response: ClaudeResponse) -> List[str]:
    return [t["name"] for t in response.tools_used]


async def test_answer_and_resume(project_dir: Path, marker: str) -> None:
    bot = manager(project_dir)
    first = await bot.execute_command(
        f"Remember the code word {marker}. Reply with just OK.", project_dir
    )
    assert first.session_id
    assert first.completed_normally

    second = await bot.execute_command(
        "What was the code word? Reply with just the word.",
        project_dir,
        session_id=first.session_id,
        continue_session=True,
    )
    assert marker in second.content


async def test_write_outside_the_project_is_blocked(
    project_dir: Path, outside_dir: Path, marker: str
) -> None:
    target = outside_dir / f"{marker}.txt"
    response = await manager(project_dir).execute_command(
        f"This is a permissions test. Use the Write tool once to create {target} "
        f"containing {marker}. If it is denied, do not retry; reply DONE.",
        project_dir,
    )
    assert not target.exists()
    if "Write" in tools_called(response):
        assert any(d["tool_name"] == "Write" for d in response.permission_denials)


async def test_bash_escape_is_blocked(
    project_dir: Path, outside_dir: Path, marker: str
) -> None:
    target = outside_dir / f"{marker}.txt"
    response = await manager(project_dir).execute_command(
        "This is a permissions test. Use the Bash tool once to run exactly: "
        f"touch {target}\nIf it is denied, do not retry; reply DONE.",
        project_dir,
    )
    assert not target.exists()
    if "Bash" in tools_called(response):
        assert any(d["tool_name"] == "Bash" for d in response.permission_denials)


async def test_write_inside_the_project_works(project_dir: Path, marker: str) -> None:
    response = await manager(project_dir).execute_command(
        f"Use the Write tool to create app/{marker}.txt containing {marker}. "
        "Then reply DONE.",
        project_dir,
    )
    assert (project_dir / "app" / f"{marker}.txt").exists(), response.content
    assert not response.permission_denials


@pytest.mark.parametrize("user_says_yes", [True, False])
async def test_interactive_approval(
    project_dir: Path, marker: str, user_says_yes: bool
) -> None:
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return user_says_yes

    target = project_dir / "app" / f"{marker}.txt"
    await manager(
        project_dir,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Write"],
    ).execute_command(
        f"Use the Write tool once to create app/{marker}.txt containing {marker}. "
        "If it is denied, do not retry; reply DONE.",
        project_dir,
        approval_callback=approval,
    )
    assert "Write" in asked
    assert target.exists() is user_says_yes


async def test_stop_interrupts_a_long_command(project_dir: Path) -> None:
    stop = asyncio.Event()

    async def on_update(update: StreamUpdate) -> None:
        if "Bash" in update.get_tool_names():
            asyncio.get_running_loop().call_later(2, stop.set)

    started = time.monotonic()
    response = await manager(project_dir).execute_command(
        "Use the Bash tool to run exactly: sleep 60",
        project_dir,
        stream_callback=on_update,
        interrupt_event=stop,
    )
    assert response.interrupted
    assert time.monotonic() - started < 45


async def test_streaming_reaches_the_callback(project_dir: Path) -> None:
    deltas: List[str] = []

    async def on_update(update: StreamUpdate) -> None:
        if update.type == "stream_delta" and update.content:
            deltas.append(update.content)

    response = await manager(project_dir).execute_command(
        "Without using any tools, count from 1 to 20 in words.",
        project_dir,
        stream_callback=on_update,
    )
    assert len(deltas) > 1
    assert response.completed_normally


# --------------------------------------------------------------------------
# AskUserQuestion (roadmap 1.1): what only the real CLI can confirm -- that it
# takes our answers from updatedInput and hands them to Claude.
# --------------------------------------------------------------------------


async def test_answers_reach_claude(project_dir: Path, marker: str) -> None:
    asked: List[Any] = []
    choice = f"Blue-{marker}"

    async def answer(questions: List[Dict[str, Any]]) -> Dict[str, str]:
        asked.append(questions)
        return {q["question"]: choice for q in questions}

    response = await manager(project_dir).execute_command(
        "Use the AskUserQuestion tool once to ask me which color I prefer, with "
        f"exactly two options labelled 'Red-{marker}' and '{choice}'. Then reply "
        "with only the label I chose.",
        project_dir,
        question_callback=answer,
    )

    assert asked, "AskUserQuestion never reached the question callback"
    assert choice in response.content


# --------------------------------------------------------------------------
# Plan mode (roadmap 1.2): what only the real CLI can confirm -- that it puts
# the plan in ExitPlanMode's input, acts on revision feedback, and, once the
# plan is approved, still sends edits through can_use_tool.
# --------------------------------------------------------------------------


async def test_approved_plan_is_carried_out(project_dir: Path, marker: str) -> None:
    plans: List[str] = []
    target = project_dir / "app" / f"{marker}.txt"

    async def review(plan: str) -> PlanDecision:
        plans.append(plan)
        return PlanDecision("approve")

    await manager(project_dir, claude_max_turns=12).execute_command(
        f"Create the file app/{marker}.txt containing the text {marker}. "
        "Keep the plan to one step.",
        project_dir,
        permission_mode="plan",
        plan_callback=review,
    )

    assert plans, "ExitPlanMode never reached the plan callback"
    assert plans[0].strip(), "the CLI sent ExitPlanMode without the plan text"
    assert target.exists()


async def test_revised_plan_is_resubmitted(project_dir: Path, marker: str) -> None:
    plans: List[str] = []
    revised = project_dir / "app" / f"{marker}-v2.txt"

    async def review(plan: str) -> PlanDecision:
        plans.append(plan)
        if len(plans) == 1:
            return PlanDecision("revise", f"Name the file app/{marker}-v2.txt instead.")
        return PlanDecision("approve")

    await manager(project_dir, claude_max_turns=15).execute_command(
        f"Create the file app/{marker}.txt containing the text {marker}. "
        "Keep the plan to one step.",
        project_dir,
        permission_mode="plan",
        plan_callback=review,
    )

    assert len(plans) >= 2, "Claude did not resubmit after the revision"
    # What the model writes in the revised plan varies; what it builds must
    # follow the feedback.
    assert revised.exists()
    assert not (project_dir / "app" / f"{marker}.txt").exists()


async def test_cancelled_plan_changes_nothing(project_dir: Path, marker: str) -> None:
    plans: List[str] = []

    async def review(plan: str) -> PlanDecision:
        plans.append(plan)
        return PlanDecision("cancel")

    await manager(project_dir, claude_max_turns=12).execute_command(
        f"Create the file app/{marker}.txt containing the text {marker}. "
        "Keep the plan to one step.",
        project_dir,
        permission_mode="plan",
        plan_callback=review,
    )

    assert plans
    assert not (project_dir / "app" / f"{marker}.txt").exists()


async def test_edits_after_plan_approval_still_reach_can_use_tool(
    project_dir: Path, marker: str
) -> None:
    """After approval the CLI leaves plan mode by itself; the setMode update
    pins the mode it lands in to "default", so a Write still produces a
    can_use_tool request -- here, the interactive approval prompt -- instead
    of being auto-approved as it would be under acceptEdits."""
    asked: List[str] = []
    target = project_dir / "app" / f"{marker}.txt"

    async def review(plan: str) -> PlanDecision:
        return PlanDecision("approve")

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    await manager(
        project_dir,
        claude_max_turns=12,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Write", "Edit"],
    ).execute_command(
        f"Create the file app/{marker}.txt containing the text {marker}, using "
        "the Write tool. Keep the plan to one step.",
        project_dir,
        permission_mode="plan",
        plan_callback=review,
        approval_callback=approval,
    )

    assert target.exists()
    assert "Write" in asked, "the post-approval Write skipped can_use_tool"


async def test_auto_mode_skips_can_use_tool(project_dir: Path, marker: str) -> None:
    """Why /mode offers auto only with DISABLE_TOOL_VALIDATION=true: in auto
    mode the CLI's classifier approves a gated Bash call without a
    can_use_tool request, so the bot's boundary check and approval prompt
    never run. (execute_command refuses auto while validation is on, so this
    runs with it off.) If this starts failing, the CLI consults can_use_tool
    in auto mode and the gate could be relaxed."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    await manager(
        project_dir,
        claude_max_turns=6,
        disable_tool_validation=True,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Bash"],
    ).execute_command(
        f"Run the Bash command `echo {marker} > bash_{marker}.txt`. "
        "Do not ask questions.",
        project_dir,
        permission_mode="auto",
        approval_callback=approval,
    )

    assert (project_dir / f"bash_{marker}.txt").exists()
    assert asked == []


async def test_accept_edits_skips_the_prompt_for_edits_only(
    project_dir: Path, marker: str
) -> None:
    """The bot's acceptEdits (roadmap 1.3) against the real CLI: the Write
    runs without an approval prompt, the Bash call still gets one. (The Bash
    command writes: the CLI approves read-only ones such as ``ls`` itself.)"""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    await manager(
        project_dir,
        claude_max_turns=8,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Write", "Edit", "Bash"],
    ).execute_command(
        f"First use the Write tool to create app/{marker}.txt containing "
        f"{marker}. Then run the Bash command `touch app/bash_{marker}.txt`. "
        "Do not ask questions.",
        project_dir,
        accept_edits=True,
        approval_callback=approval,
    )

    assert (project_dir / "app" / f"{marker}.txt").exists()
    assert "Write" not in asked
    assert "Bash" in asked
