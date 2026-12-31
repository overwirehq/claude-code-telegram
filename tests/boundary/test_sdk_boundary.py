"""Replay tests for the bot <-> Claude Code CLI boundary.

Each test runs the real ``ClaudeSDKManager.execute_command`` and the real
``ClaudeSDKClient`` against the fake CLI in ``tests/harness/fake_cli.py``. Only
the subprocess is fake, so these catch what the mocked unit tests in
``tests/unit/test_claude`` cannot: what reaches the CLI's argv, whether a tool
call actually reaches ``can_use_tool``, and what our code makes of the message
stream that comes back.

Tests marked ``xfail(strict=True)`` pin a bug that is open on ``main`` (the
reason names the issue). When the fix lands the test starts passing, strict
xfail turns that into a failure, and the marker should be deleted in the same
PR as the fix.
"""

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from claude_agent_sdk import ToolPermissionContext

from src.claude.exceptions import ClaudeMCPError, ClaudeTimeoutError
from src.claude.sdk_integration import (
    GUARDED_TOOLS,
    PLAN_MISSING_MSG,
    PLAN_MODE_EDIT_MSG,
    PLAN_REJECTED_MSG,
    QUESTION_NO_USER_MSG,
    QUESTION_UNANSWERED_MSG,
    TASK_STOPPED_MSG,
    PlanDecision,
    StreamUpdate,
    _make_can_use_tool_callback,
)
from tests.boundary.conftest import make_manager
from tests.harness.fake_cli import (
    FakeCLI,
    result,
    rule_matches,
    scripted,
    text,
    tool_use,
)

# --------------------------------------------------------------------------
# Basic run shape
# --------------------------------------------------------------------------


async def test_text_answer_round_trip(fake_cli: FakeCLI, project_dir: Path) -> None:
    fake_cli.play("text_only")

    response = await make_manager(project_dir).execute_command(
        "What is 2 + 2?", project_dir
    )

    assert response.content == "4"
    assert response.session_id == fake_cli.session_id
    assert response.cost == pytest.approx(0.0021)
    assert response.result_subtype == "success"
    assert response.completed_normally
    assert not response.permission_denials
    # The prompt reached the CLI as a user message, after the initialize
    # handshake the SDK always performs.
    state = fake_cli.last
    assert state.prompts == ["What is 2 + 2?"]
    assert state.control_requests_received[0]["subtype"] == "initialize"


async def test_argv_carries_the_run_limits(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only")

    await make_manager(
        project_dir, claude_max_turns=7, claude_max_cost_per_request=1.5
    ).execute_command("hi", project_dir)

    state = fake_cli.last
    assert state.flag("--max-turns") == "7"
    assert state.flag("--max-budget-usd") == "1.5"
    assert state.flag("--output-format") == "stream-json"
    assert str(project_dir) in (state.flag("--system-prompt") or "")


async def test_resume_passes_the_session_to_the_cli(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only")

    response = await make_manager(project_dir).execute_command(
        "and again", project_dir, session_id="sess-earlier", continue_session=True
    )

    assert fake_cli.last.flag("--resume") == "sess-earlier"
    assert response.session_id == "sess-earlier"


async def test_image_prompt_is_sent_as_content_blocks(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only")

    await make_manager(project_dir).execute_command(
        "What is in this picture?",
        project_dir,
        images=[{"media_type": "image/jpeg", "data": "aGVsbG8="}],
    )

    (content,) = fake_cli.last.prompts
    assert isinstance(content, list)
    assert content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/jpeg"
    assert content[-1] == {"type": "text", "text": "What is in this picture?"}


# --------------------------------------------------------------------------
# Tool permissions: what reaches can_use_tool (#219, #221, #244)
# --------------------------------------------------------------------------


async def test_guarded_tools_are_routed_through_can_use_tool(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """#219: a guarded tool left in --allowedTools is never checked."""
    fake_cli.play("edit_inside_and_outside")

    await make_manager(project_dir).execute_command("fix the config", project_dir)

    state = fake_cli.last
    assert not GUARDED_TOOLS & set(state.allowed_rules)
    assert state.flag("--permission-prompt-tool") == "stdio"
    assert all(d.asked_sdk for d in state.decisions)


async def test_write_inside_is_allowed_and_outside_is_denied(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("edit_inside_and_outside")

    response = await make_manager(project_dir).execute_command(
        "fix the config", project_dir
    )

    inside, outside = fake_cli.last.decisions
    assert inside.outcome == "allowed"
    assert outside.outcome == "denied"
    assert "outside approved directory" in (outside.message or "")
    # The denial the CLI reports comes back on the response, so the footer
    # can list it (#236).
    assert [d["tool_name"] for d in response.permission_denials] == ["Write"]
    assert response.permission_denials[0]["tool_input"]["file_path"] == "/etc/hosts"


@pytest.mark.parametrize(
    "command, permitted",
    [
        ("ls -la", True),
        ("rm -rf app/build", True),
        ("rm -rf /etc/nginx", False),
        ("touch app/x && mv app/x /tmp/escaped", False),
    ],
)
async def test_bash_boundary_check_runs_on_every_call(
    fake_cli: FakeCLI, project_dir: Path, command: str, permitted: bool
) -> None:
    fake_cli.script(
        scripted(tool_use("Bash", {"command": command}), text("ok"), result())
    )

    await make_manager(project_dir).execute_command("run it", project_dir)

    decision = fake_cli.last.decision_for("Bash")
    assert decision.asked_sdk, "Bash bypassed can_use_tool"
    assert decision.permitted is permitted


async def test_read_outside_the_project_is_asked_and_denied(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """The CLI reads inside cwd without asking, so the boundary check only
    ever sees reads that leave it -- which are exactly the ones to deny."""
    fake_cli.script(
        scripted(
            tool_use("Read", {"file_path": "app/main.py"}),
            tool_use("Read", {"file_path": "/etc/passwd"}, tool_id="toolu_02"),
            result(),
        )
    )

    await make_manager(project_dir).execute_command("read", project_dir)

    inside, outside = fake_cli.last.decisions
    assert inside.outcome == "read_in_cwd"
    assert outside.asked_sdk and outside.denied


async def test_sandboxed_bash_is_not_auto_approved_while_checks_are_on(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """#219's second bypass: autoAllowBashIfSandboxed skips the callback."""
    fake_cli.script(scripted(tool_use("Bash", {"command": "ls"}), result()))

    await make_manager(project_dir, sandbox_enabled=True).execute_command(
        "ls", project_dir
    )

    state = fake_cli.last
    assert state.settings["sandbox"]["autoAllowBashIfSandboxed"] is False
    assert state.decision_for("Bash").asked_sdk


async def test_disable_tool_validation_is_fully_permissive(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """DISABLE_TOOL_VALIDATION=true: documented to skip every check."""
    fake_cli.script(scripted(tool_use("Bash", {"command": "ls"}), result()))

    await make_manager(
        project_dir, disable_tool_validation=True, sandbox_enabled=True
    ).execute_command("ls", project_dir)

    state = fake_cli.last
    assert state.allowed_rules == []
    assert state.decision_for("Bash").outcome == "sandbox_auto"


async def test_no_allow_rule_for_a_guarded_tool_reaches_the_cli(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only")

    await make_manager(
        project_dir, claude_allowed_tools=["Read", "Bash(git:*)", "Write(*)", "Glob"]
    ).execute_command("hi", project_dir)

    leaked = [
        rule
        for rule in fake_cli.last.allowed_rules
        if rule.split("(", 1)[0] in GUARDED_TOOLS
    ]
    assert leaked == []


async def test_scoped_rule_cannot_skip_the_file_boundary(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "/etc/cron.d/job", "content": "x"}),
            result(),
        )
    )

    await make_manager(project_dir, claude_allowed_tools=["Write(*)"]).execute_command(
        "schedule it", project_dir
    )

    decision = fake_cli.last.decision_for("Write")
    assert decision.asked_sdk, "Write(*) pre-approved the call"
    assert not decision.permitted


async def test_unlisted_tool_is_blocked(fake_cli: FakeCLI, project_dir: Path) -> None:
    fake_cli.script(
        scripted(tool_use("WebFetch", {"url": "https://example.com"}), result())
    )

    await make_manager(project_dir, claude_allowed_tools=["Read"]).execute_command(
        "fetch it", project_dir
    )

    assert fake_cli.last.decision_for("WebFetch").denied


async def test_listed_tool_still_runs_when_the_allowlist_is_enforced(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """Whatever fixes #221 must not block tools that *are* on the list."""
    fake_cli.script(
        scripted(
            tool_use("Read", {"file_path": "app/main.py"}),
            tool_use("Glob", {"pattern": "*.py"}, tool_id="toolu_02"),
            result(),
        )
    )

    await make_manager(
        project_dir, claude_allowed_tools=["Read", "Glob"]
    ).execute_command("look", project_dir)

    assert fake_cli.last.decision_for("Read").permitted
    assert fake_cli.last.decision_for("Glob").permitted


async def test_exit_plan_mode_is_not_blocked_by_the_allowlist(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """A plan-mode run must be able to submit its plan even though
    ExitPlanMode is not on the (default or custom) allowlist."""
    fake_cli.script(scripted(tool_use("ExitPlanMode", {"plan": "1. do it"}), result()))

    await make_manager(project_dir, claude_allowed_tools=["Read"]).execute_command(
        "plan it", project_dir
    )

    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.outcome != "denied_by_hook"
    assert decision.permitted


# --------------------------------------------------------------------------
# Interactive approval (#217)
# --------------------------------------------------------------------------


def _approval_manager(project_dir: Path, **overrides: Any) -> Any:
    return make_manager(
        project_dir,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Bash", "Write", "Edit"],
        **overrides,
    )


@pytest.mark.parametrize("user_says_yes", [True, False])
async def test_approval_prompt_decides_the_call(
    fake_cli: FakeCLI, project_dir: Path, user_says_yes: bool
) -> None:
    asked: List[Dict[str, Any]] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append({"tool": tool_name, "input": tool_input})
        return user_says_yes

    fake_cli.script(
        scripted(
            tool_use("Edit", {"file_path": "app/main.py", "old_string": "a"}),
            text("done"),
            result(),
        )
    )

    response = await _approval_manager(project_dir).execute_command(
        "edit it", project_dir, approval_callback=approval
    )

    assert [a["tool"] for a in asked] == ["Edit"]
    decision = fake_cli.last.decision_for("Edit")
    assert decision.permitted is user_says_yes
    if not user_says_yes:
        assert decision.message == "Denied by user via Telegram"
        assert response.permission_denials[0]["tool_name"] == "Edit"


async def test_static_check_runs_before_the_approval_prompt(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """A call outside the boundary is denied without asking the user."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "/etc/passwd", "content": ""}), result()
        )
    )

    await _approval_manager(project_dir).execute_command(
        "write it", project_dir, approval_callback=approval
    )

    assert asked == []
    assert not fake_cli.last.decision_for("Write").permitted


async def test_session_grant_keeps_every_call_on_can_use_tool(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """An "Allow for this session" grant (roadmap 1.4) lives in the bot, not a CLI
    allow rule: after it, later calls still reach can_use_tool, so the
    boundary check still denies a write outside the project. Only the prompt
    is skipped."""
    from src.bot.utils.tool_grants import grant_rule, is_granted

    grants: set = set()
    prompted: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        if is_granted(grants, tool_name, tool_input):
            return True
        prompted.append(tool_input["file_path"])
        rule = grant_rule(tool_name, tool_input)
        assert rule is not None
        grants.add(rule)  # the user pressed "Allow Write for this session"
        return True

    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "a.py", "content": ""}, tool_id="toolu_a"),
            tool_use("Write", {"file_path": "b.py", "content": ""}, tool_id="toolu_b"),
            tool_use(
                "Write", {"file_path": "/etc/passwd", "content": ""}, tool_id="toolu_c"
            ),
            result(),
        )
    )

    await _approval_manager(project_dir).execute_command(
        "write them", project_dir, approval_callback=approval
    )

    assert prompted == ["a.py"]
    decisions = [d for d in fake_cli.last.decisions if d.tool_name == "Write"]
    assert [d.asked_sdk for d in decisions] == [True, True, True]
    assert [d.permitted for d in decisions] == [True, True, False]


async def test_gated_tool_is_stripped_even_when_not_guarded(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """Approval can gate tools outside GUARDED_TOOLS; they must reach the
    callback too, or the prompt never shows."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return False

    fake_cli.script(
        scripted(tool_use("WebFetch", {"url": "https://example.com"}), result())
    )

    await make_manager(
        project_dir,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["WebFetch"],
    ).execute_command("fetch", project_dir, approval_callback=approval)

    assert "WebFetch" not in fake_cli.last.allowed_rules
    assert asked == ["WebFetch"]
    assert not fake_cli.last.decision_for("WebFetch").permitted


async def test_approval_callback_crash_fails_closed(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        raise RuntimeError("telegram is down")

    fake_cli.script(
        scripted(tool_use("Bash", {"command": "make deploy"}), text("ok"), result())
    )

    await _approval_manager(project_dir).execute_command(
        "deploy", project_dir, approval_callback=approval
    )

    decision = fake_cli.last.decision_for("Bash")
    assert not decision.permitted
    assert "telegram is down" in (decision.message or "")


# --------------------------------------------------------------------------
# How runs end (#172, #230, #236, #240)
# --------------------------------------------------------------------------


async def test_turn_limit_mid_task_is_not_reported_as_success(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("max_turns_mid_task")

    response = await make_manager(project_dir).execute_command(
        "audit the repo", project_dir
    )

    assert response.result_subtype == "error_max_turns"
    assert not response.completed_normally
    assert response.num_turns == 10
    assert response.content == TASK_STOPPED_MSG.format(tools_summary="Glob, Grep")


async def test_empty_provider_result_falls_back_to_assistant_text(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("provider_empty_result")

    response = await make_manager(project_dir).execute_command("hi", project_dir)

    assert response.content == "The answer is in the assistant message."


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------


async def test_streaming_delivers_deltas_and_tool_calls(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    updates: List[StreamUpdate] = []

    async def on_update(update: StreamUpdate) -> None:
        updates.append(update)

    fake_cli.play("streaming_answer")

    response = await make_manager(project_dir).execute_command(
        "what does main do?", project_dir, stream_callback=on_update
    )

    assert fake_cli.last.has_flag("--include-partial-messages")
    deltas = [u.content for u in updates if u.type == "stream_delta"]
    assert deltas == ["Let me ", "look.", "It prints hi."]
    tool_names = [name for u in updates for name in u.get_tool_names()]
    assert tool_names == ["Read"]
    assert response.content == "It prints hi."


async def test_no_partial_messages_without_a_stream_callback(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("streaming_answer")

    await make_manager(project_dir).execute_command("what does main do?", project_dir)

    state = fake_cli.last
    assert not state.has_flag("--include-partial-messages")
    assert not [m for m in state.emitted if m["type"] == "stream_event"]


async def test_a_failing_stream_callback_does_not_kill_the_run(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def on_update(update: StreamUpdate) -> None:
        raise RuntimeError("telegram edit failed")

    fake_cli.play("streaming_answer")

    response = await make_manager(project_dir).execute_command(
        "what does main do?", project_dir, stream_callback=on_update
    )

    assert response.content == "It prints hi."


# --------------------------------------------------------------------------
# Stop, timeout and retry
# --------------------------------------------------------------------------


async def test_stop_interrupts_a_running_command(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    stop = asyncio.Event()

    async def on_update(update: StreamUpdate) -> None:
        if update.type == "assistant":
            stop.set()  # the user presses Stop once work is visible

    fake_cli.play("long_running")

    response = await asyncio.wait_for(
        make_manager(project_dir).execute_command(
            "run the tests",
            project_dir,
            stream_callback=on_update,
            interrupt_event=stop,
        ),
        timeout=3,
    )

    assert response.interrupted
    assert fake_cli.last.closed
    assert [t["name"] for t in response.tools_used] == []  # no ResultMessage


async def test_timeout_closes_the_cli(fake_cli: FakeCLI, project_dir: Path) -> None:
    fake_cli.play("long_running")

    with pytest.raises(ClaudeTimeoutError):
        await make_manager(project_dir, claude_timeout_seconds=1).execute_command(
            "run the tests", project_dir
        )

    assert fake_cli.last.closed


async def test_transient_connect_failure_is_retried(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only").fail_connect("CLI process exited unexpectedly")

    response = await make_manager(
        project_dir, claude_retry_max_attempts=3
    ).execute_command("hi", project_dir)

    assert len(fake_cli.transports) == 2
    assert response.content == "4"


async def test_mcp_connect_failure_is_not_retried(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.play("text_only").fail_connect("MCP server 'github' failed to start")

    with pytest.raises(ClaudeMCPError):
        await make_manager(project_dir, claude_retry_max_attempts=3).execute_command(
            "hi", project_dir
        )

    assert len(fake_cli.transports) == 1


# --------------------------------------------------------------------------
# The fake's own rule emulation (kept honest by tests/live)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rule, tool, tool_input, expected",
    [
        ("Bash", "Bash", {"command": "rm -rf /"}, True),
        ("Bash(git:*)", "Bash", {"command": "git status"}, True),
        ("Bash(git:*)", "Bash", {"command": "gitk"}, False),
        ("Bash(git:*)", "Bash", {"command": "git status && rm -rf /"}, False),
        ("Write(*)", "Write", {"file_path": "/etc/hosts"}, True),
        ("Read(//etc/**)", "Read", {"file_path": "/etc/passwd"}, True),
        ("Read(//etc/**)", "Read", {"file_path": "/home/x"}, False),
        ("Read", "Write", {"file_path": "a"}, False),
    ],
)
def test_rule_matching(
    rule: str, tool: str, tool_input: Dict[str, Any], expected: bool
) -> None:
    assert rule_matches(rule, tool, tool_input) is expected


# --------------------------------------------------------------------------
# AskUserQuestion (roadmap 1.1)
# --------------------------------------------------------------------------

_QUESTIONS = [
    {
        "question": "Which database?",
        "header": "Database",
        "options": [{"label": "Postgres"}, {"label": "SQLite"}],
        "multiSelect": False,
    },
    {
        "question": "Which features?",
        "header": "Features",
        "options": [{"label": "Auth"}, {"label": "Billing"}],
        "multiSelect": True,
    },
]


def _ask(**extra: Any) -> Dict[str, Any]:
    return scripted(
        tool_use("AskUserQuestion", {"questions": _QUESTIONS, **extra}),
        text("ok"),
        result(),
    )


async def test_answers_reach_claude_as_the_tool_input(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    asked: List[Any] = []

    async def answer(questions: List[Dict[str, Any]]) -> Dict[str, str]:
        asked.append(questions)
        return {"Which database?": "Postgres", "Which features?": "Auth, Billing"}

    fake_cli.script(_ask())
    await make_manager(
        project_dir, claude_allowed_tools=["Read", "AskUserQuestion"]
    ).execute_command("plan it", project_dir, question_callback=answer)

    # A listed AskUserQuestion would be pre-approved and reach Claude with no
    # answers, so it is routed to can_use_tool instead.
    assert "AskUserQuestion" not in fake_cli.last.allowed_rules
    assert asked == [_QUESTIONS]
    decision = fake_cli.last.decision_for("AskUserQuestion")
    assert decision.asked_sdk and decision.permitted
    assert decision.updated_input == {
        "questions": _QUESTIONS,
        "answers": {"Which database?": "Postgres", "Which features?": "Auth, Billing"},
    }


async def test_unanswered_questions_tell_claude_to_proceed(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def no_answer(questions: List[Dict[str, Any]]) -> None:
        return None

    fake_cli.script(_ask())
    await make_manager(project_dir).execute_command(
        "plan it", project_dir, question_callback=no_answer
    )

    decision = fake_cli.last.decision_for("AskUserQuestion")
    assert decision.denied
    assert decision.message == QUESTION_UNANSWERED_MSG


async def test_runs_with_nobody_to_ask_tell_claude_so(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """Webhook and scheduled runs pass no question callback."""
    fake_cli.script(_ask())
    await make_manager(
        project_dir, claude_allowed_tools=["AskUserQuestion"]
    ).execute_command("nightly", project_dir)

    decision = fake_cli.last.decision_for("AskUserQuestion")
    assert decision.asked_sdk and decision.denied
    assert decision.message == QUESTION_NO_USER_MSG


async def test_a_crashing_prompt_does_not_fail_the_run(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def broken(questions: List[Dict[str, Any]]) -> Dict[str, str]:
        raise RuntimeError("telegram is down")

    fake_cli.script(_ask())
    response = await make_manager(project_dir).execute_command(
        "plan it", project_dir, question_callback=broken
    )

    assert fake_cli.last.decision_for("AskUserQuestion").denied
    assert response.content == "ok"


async def test_waiting_for_an_answer_does_not_count_toward_the_timeout(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def slow_human(questions: List[Dict[str, Any]]) -> Dict[str, str]:
        await asyncio.sleep(2.5)
        return {"Which database?": "SQLite", "Which features?": "Auth"}

    fake_cli.script(_ask())
    response = await make_manager(
        project_dir, claude_timeout_seconds=1
    ).execute_command("plan it", project_dir, question_callback=slow_human)

    assert fake_cli.last.decision_for("AskUserQuestion").permitted
    assert response.content == "ok"


async def test_waiting_for_approval_does_not_count_toward_the_timeout(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def slow_approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        await asyncio.sleep(2.5)
        return True

    fake_cli.script(
        scripted(
            tool_use("Edit", {"file_path": "app/main.py", "old_string": "a"}),
            text("done"),
            result(),
        )
    )
    response = await _approval_manager(
        project_dir, claude_timeout_seconds=1
    ).execute_command("edit it", project_dir, approval_callback=slow_approval)

    assert fake_cli.last.decision_for("Edit").permitted
    assert response.content == "done"


# --------------------------------------------------------------------------
# Plan mode (roadmap 1.2)
# --------------------------------------------------------------------------

_PLAN = "1. Add a `users` table\n2. Write the migration\n3. Test it"


def _exit_plan(**tool_input: Any) -> Dict[str, Any]:
    return scripted(
        tool_use("ExitPlanMode", tool_input or {"plan": _PLAN}),
        text("ok"),
        result(),
    )


def _verdict(decision: Optional[PlanDecision], seen: Optional[List[str]] = None):
    async def review(plan: str) -> Optional[PlanDecision]:
        if seen is not None:
            seen.append(plan)
        return decision

    return review


async def test_plan_run_starts_in_plan_mode(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.script(scripted(text("exploring"), result()))

    await make_manager(project_dir).execute_command(
        "add users", project_dir, permission_mode="plan"
    )

    assert fake_cli.last.flag("--permission-mode") == "plan"


async def test_approving_a_plan_switches_the_session_to_default_mode(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    seen: List[str] = []
    fake_cli.script(_exit_plan())

    await make_manager(
        project_dir, claude_allowed_tools=["Read", "ExitPlanMode"]
    ).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve"), seen),
    )

    assert "ExitPlanMode" not in fake_cli.last.allowed_rules
    assert seen == [_PLAN]
    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.asked_sdk and decision.permitted
    # "default", not acceptEdits: guarded tools keep going through
    # can_use_tool, so the boundary checks still apply after approval.
    assert decision.updated_permissions == [
        {"type": "setMode", "mode": "default", "destination": "session"}
    ]


async def test_revision_feedback_goes_back_to_claude(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.script(_exit_plan())

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("revise", "Use SQLite, not Postgres")),
    )

    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.denied and not decision.interrupt
    assert "Use SQLite, not Postgres" in (decision.message or "")
    assert "call ExitPlanMode again" in (decision.message or "")


@pytest.mark.parametrize(
    "verdict",
    [PlanDecision("cancel"), None, PlanDecision("revise", "")],
    ids=["cancel", "no-answer", "empty-revision"],
)
async def test_an_unapproved_plan_stops_the_run(
    fake_cli: FakeCLI, project_dir: Path, verdict: Optional[PlanDecision]
) -> None:
    fake_cli.script(_exit_plan())

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(verdict),
    )

    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.denied and decision.interrupt
    assert decision.message == PLAN_REJECTED_MSG


async def test_a_crashing_plan_prompt_fails_closed(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    async def broken(plan: str) -> PlanDecision:
        raise RuntimeError("telegram is down")

    fake_cli.script(_exit_plan())
    await make_manager(project_dir).execute_command(
        "add users", project_dir, permission_mode="plan", plan_callback=broken
    )

    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.denied and decision.interrupt


async def test_runs_without_a_reviewer_keep_the_cli_behaviour(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """Webhook and scheduled runs have nobody to approve a plan."""
    fake_cli.script(_exit_plan())

    await make_manager(project_dir).execute_command("nightly", project_dir)

    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.permitted and decision.updated_permissions is None


async def test_plan_is_read_from_the_plans_directory_only(
    fake_cli: FakeCLI,
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    plans = home / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "plan.md").write_text("plan from file")
    secret = home / ".claude" / "settings.md"
    secret.write_text("not a plan")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    seen: List[str] = []
    fake_cli.script(
        scripted(
            tool_use("ExitPlanMode", {"planFilePath": str(plans / "plan.md")}),
            tool_use("ExitPlanMode", {"planFilePath": str(secret)}, tool_id="toolu_02"),
            result(),
        )
    )
    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("revise", "again"), seen),
    )

    # The file outside the plans directory is ignored, leaving no plan, so
    # that call is bounced back without reaching the user.
    assert seen == ["plan from file"]
    second = fake_cli.last.decisions[-1]
    assert second.denied and second.message == PLAN_MISSING_MSG


@pytest.mark.parametrize("tool_input", [{}, {"plan": "   "}], ids=["none", "blank"])
async def test_a_plan_without_text_goes_back_to_claude(
    fake_cli: FakeCLI, project_dir: Path, tool_input: Dict[str, Any]
) -> None:
    """Claude sometimes calls ExitPlanMode before writing its plan file."""
    seen: List[str] = []
    fake_cli.script(
        scripted(tool_use("ExitPlanMode", tool_input), text("ok"), result())
    )

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve"), seen),
    )

    assert seen == []
    decision = fake_cli.last.decision_for("ExitPlanMode")
    assert decision.denied and not decision.interrupt
    assert decision.message == PLAN_MISSING_MSG


# --------------------------------------------------------------------------
# Permission modes (roadmap 1.3)
# --------------------------------------------------------------------------


async def test_accept_edits_skips_the_prompt_for_edits_only(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """The bot's acceptEdits keeps the CLI in default mode and every call on
    can_use_tool: edits skip the approval prompt but not the path check,
    and Bash still asks."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "a.py", "content": ""}, tool_id="t1"),
            tool_use("Edit", {"file_path": "a.py", "old_string": "x"}, tool_id="t2"),
            tool_use("Write", {"file_path": "/etc/hosts", "content": ""}, tool_id="t3"),
            tool_use("Bash", {"command": "ls"}, tool_id="t4"),
            result(),
        )
    )

    await _approval_manager(project_dir).execute_command(
        "go", project_dir, approval_callback=approval, accept_edits=True
    )

    assert fake_cli.last.flag("--permission-mode") is None
    assert asked == ["Bash"]
    decisions = fake_cli.last.decisions
    assert all(d.asked_sdk for d in decisions)
    assert [d.permitted for d in decisions] == [True, True, False, True]


async def test_accept_edits_takes_effect_only_after_the_plan_is_approved(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """/plan in an acceptEdits conversation: an edit before approval is
    refused outright, and the approval prompt is skipped only after it."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "a.py", "content": ""}, tool_id="t1"),
            tool_use("ExitPlanMode", {"plan": _PLAN}, tool_id="t2"),
            tool_use("Write", {"file_path": "b.py", "content": ""}, tool_id="t3"),
            result(),
        )
    )

    await _approval_manager(project_dir).execute_command(
        "go",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve")),
        approval_callback=approval,
        accept_edits=True,
    )

    early, late = [d for d in fake_cli.last.decisions if d.tool_name == "Write"]
    assert early.outcome == "denied_by_hook"
    assert late.asked_sdk and late.permitted
    assert asked == []


async def test_accept_edits_waits_for_plan_approval_in_the_callback(
    project_dir: Path,
) -> None:
    """Behind the hook, can_use_tool itself does not skip the prompt for an
    edit while a /plan run's plan is still pending."""
    asked: List[str] = []

    async def approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    can_use_tool = _make_can_use_tool_callback(
        security_validator=None,
        working_directory=project_dir,
        approved_directory=project_dir,
        approval_callback=approval,
        approval_tool_names=frozenset({"Write"}),
        plan_callback=_verdict(PlanDecision("approve")),
        accept_edits=True,
        starts_in_plan_mode=True,
    )
    write = {"file_path": "a.py", "content": ""}
    context = ToolPermissionContext()

    await can_use_tool("Write", write, context)
    assert asked == ["Write"]
    await can_use_tool("ExitPlanMode", {"plan": _PLAN}, context)
    await can_use_tool("Write", write, context)
    assert asked == ["Write"]


@pytest.mark.parametrize("mode", ["acceptEdits", "auto", "bypassPermissions"])
async def test_unchecked_cli_modes_are_refused_while_validation_is_on(
    fake_cli: FakeCLI, project_dir: Path, mode: str
) -> None:
    """These CLI modes approve tool calls without asking can_use_tool, so
    passing one would switch the boundary checks off. Whatever the caller
    asks for, the CLI stays in its default mode and guarded calls are still
    checked."""
    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": "/etc/hosts", "content": ""}), result()
        )
    )

    await make_manager(project_dir).execute_command(
        "go", project_dir, permission_mode=mode  # type: ignore[arg-type]
    )

    assert fake_cli.last.flag("--permission-mode") is None
    decision = fake_cli.last.decision_for("Write")
    assert decision.asked_sdk and not decision.permitted


@pytest.mark.parametrize("mode", ["auto", "bypassPermissions"])
async def test_unchecked_cli_modes_pass_when_validation_is_off(
    fake_cli: FakeCLI, project_dir: Path, mode: str
) -> None:
    fake_cli.script(scripted(text("ok"), result()))

    await make_manager(project_dir, disable_tool_validation=True).execute_command(
        "go", project_dir, permission_mode=mode  # type: ignore[arg-type]
    )

    assert fake_cli.last.flag("--permission-mode") == mode


async def test_approved_plan_returns_to_the_conversation_mode(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """/plan in a bypass conversation lands back in bypass after approval."""
    fake_cli.script(_exit_plan())

    await make_manager(project_dir, disable_tool_validation=True).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve")),
        plan_approved_mode="bypassPermissions",
    )

    assert fake_cli.last.decision_for("ExitPlanMode").updated_permissions == [
        {"type": "setMode", "mode": "bypassPermissions", "destination": "session"}
    ]


@pytest.mark.parametrize("after", ["acceptEdits", "auto", "bypassPermissions", "plan"])
async def test_post_plan_mode_falls_back_to_default_while_validation_is_on(
    fake_cli: FakeCLI, project_dir: Path, after: str
) -> None:
    fake_cli.script(_exit_plan())

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve")),
        plan_approved_mode=after,  # type: ignore[arg-type]
    )

    assert fake_cli.last.decision_for("ExitPlanMode").updated_permissions == [
        {"type": "setMode", "mode": "default", "destination": "session"}
    ]


# --------------------------------------------------------------------------
# Plan mode is read-only until the plan is approved
# --------------------------------------------------------------------------


def _write(name: str, tool_id: str) -> Dict[str, Any]:
    return tool_use(
        "Write", {"file_path": f"app/{name}", "content": "x"}, tool_id=tool_id
    )


def _decisions(fake_cli: FakeCLI, tool_name: str) -> List[Any]:
    return [d for d in fake_cli.last.decisions if d.tool_name == tool_name]


async def test_plan_mode_blocks_writes_until_the_plan_is_approved(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """The CLI sends a Write in plan mode to can_use_tool, which would allow
    any path inside the project; the bot's hook has to refuse it."""
    seen: List[str] = []
    fake_cli.script(
        scripted(
            _write("early.py", "toolu_01"),
            tool_use("ExitPlanMode", {"plan": _PLAN}, tool_id="toolu_02"),
            _write("late.py", "toolu_03"),
            text("done"),
            result(),
        )
    )

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve"), seen),
    )

    early, late = _decisions(fake_cli, "Write")
    assert early.outcome == "denied_by_hook"
    assert early.message == PLAN_MODE_EDIT_MSG
    assert seen == [_PLAN]
    assert late.asked_sdk and late.permitted


async def test_plan_mode_and_the_allowlist_are_both_enforced(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    """Both rules are PreToolUse hooks; neither may replace the other."""
    fake_cli.script(
        scripted(
            _write("early.py", "toolu_01"),
            tool_use("WebSearch", {"query": "x"}, tool_id="toolu_02"),
            tool_use("ExitPlanMode", {"plan": _PLAN}, tool_id="toolu_03"),
            _write("late.py", "toolu_04"),
            result(),
        )
    )

    await make_manager(
        project_dir, claude_allowed_tools=["Read", "Write"]
    ).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("approve"), []),
    )

    early, late = _decisions(fake_cli, "Write")
    assert early.outcome == "denied_by_hook"
    assert fake_cli.last.decision_for("WebSearch").outcome == "denied_by_hook"
    assert late.permitted


async def test_plan_mode_claude_enters_itself_is_read_only_too(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.script(
        scripted(
            _write("before.py", "toolu_01"),
            tool_use("EnterPlanMode", {}, tool_id="toolu_02"),
            _write("during.py", "toolu_03"),
            tool_use("ExitPlanMode", {"plan": _PLAN}, tool_id="toolu_04"),
            _write("after.py", "toolu_05"),
            result(),
        )
    )

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        plan_callback=_verdict(PlanDecision("approve")),
    )

    before, during, after = _decisions(fake_cli, "Write")
    assert before.permitted
    assert during.outcome == "denied_by_hook"
    assert after.permitted


async def test_a_plan_sent_back_for_revision_stays_read_only(
    fake_cli: FakeCLI, project_dir: Path
) -> None:
    fake_cli.script(
        scripted(
            tool_use("ExitPlanMode", {"plan": _PLAN}, tool_id="toolu_01"),
            tool_use(
                "Edit",
                {"file_path": "app/main.py", "old_string": "a", "new_string": "b"},
                tool_id="toolu_02",
            ),
            result(),
        )
    )

    await make_manager(project_dir).execute_command(
        "add users",
        project_dir,
        permission_mode="plan",
        plan_callback=_verdict(PlanDecision("revise", "smaller")),
    )

    assert fake_cli.last.decision_for("Edit").outcome == "denied_by_hook"


async def test_the_plan_file_stays_writable_in_plan_mode(
    fake_cli: FakeCLI,
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    (home / ".claude" / "plans").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    plan_file = home / ".claude" / "plans" / "plan.md"
    fake_cli.script(
        scripted(
            tool_use("Write", {"file_path": str(plan_file), "content": _PLAN}),
            result(),
        )
    )

    await make_manager(project_dir).execute_command(
        "add users", project_dir, permission_mode="plan"
    )

    assert fake_cli.last.decision_for("Write").permitted
