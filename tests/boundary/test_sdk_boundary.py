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
from typing import Any, Dict, List

import pytest

from src.claude.exceptions import ClaudeMCPError, ClaudeTimeoutError
from src.claude.sdk_integration import (
    GUARDED_TOOLS,
    TASK_STOPPED_MSG,
    StreamUpdate,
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


@pytest.mark.xfail(
    strict=True,
    reason="#221: a tool left out of CLAUDE_ALLOWED_TOOLS is still allowed",
)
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
