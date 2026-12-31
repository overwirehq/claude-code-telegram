"""Tests for interactive tool-approval (Allow/Deny) feature.

Covers:
- _make_tool_approval_callback sends a prompt and resolves once answered
- Timeout auto-denies (fail closed) and cleans up pending state
- _handle_tool_approval_callback routing (owner-only, double-answer, unknown id)
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.orchestrator import MessageOrchestrator, PendingToolApproval
from src.config.settings import Settings

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(tmp_path):
    return Settings(
        telegram_bot_token="test:token",
        telegram_bot_username="testbot",
        approved_directory=tmp_path,
        agentic_mode=True,
        interactive_tool_approval=True,
        interactive_tool_approval_tools=["Bash"],
    )


@pytest.fixture
def orchestrator(settings):
    deps: dict = {}
    return MessageOrchestrator(settings, deps)


def _make_bot():
    bot = AsyncMock()
    sent_message = AsyncMock()
    bot.send_message = AsyncMock(return_value=sent_message)
    return bot


# ---------------------------------------------------------------------------
# _make_tool_approval_callback
# ---------------------------------------------------------------------------


class TestMakeToolApprovalCallback:
    async def test_sends_prompt_and_grants_on_allow(self, orchestrator):
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        task = asyncio.ensure_future(request_approval("Bash", {"command": "echo hi"}))
        await asyncio.sleep(0)  # let it register + send the prompt

        bot.send_message.assert_awaited_once()
        assert len(orchestrator._pending_tool_approvals) == 1
        request_id = next(iter(orchestrator._pending_tool_approvals))
        pending = orchestrator._pending_tool_approvals[request_id]
        assert pending.user_id == 100

        pending.future.set_result(True)
        result = await task

        assert result is True
        assert request_id not in orchestrator._pending_tool_approvals

    async def test_denies_on_deny(self, orchestrator):
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        task = asyncio.ensure_future(request_approval("Bash", {"command": "echo hi"}))
        await asyncio.sleep(0)

        request_id = next(iter(orchestrator._pending_tool_approvals))
        orchestrator._pending_tool_approvals[request_id].future.set_result(False)

        assert await task is False

    async def test_timeout_denies_and_cleans_up(self, orchestrator):
        """With no response, wait_for(timeout=0) times out immediately -> deny (default)."""
        orchestrator.settings.interactive_tool_approval_timeout_seconds = 0
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        result = await request_approval("Bash", {"command": "echo hi"})

        assert result is False
        assert orchestrator._pending_tool_approvals == {}
        bot.send_message.return_value.edit_text.assert_awaited_once()
        edit_text_args = bot.send_message.return_value.edit_text.await_args
        assert "denied" in edit_text_args.args[0].lower()

    async def test_pending_entry_registered_before_send_message(self, orchestrator):
        """The request must be resolvable the instant send_message returns.

        Regression test: previously the pending entry was registered *after*
        send_message, so a click landing in that window found nothing,
        answered "Already handled.", and left the future unresolved until
        the full timeout elapsed. Registering first closes the window.
        """
        registered_before_send = False

        async def fake_send_message(**kwargs):
            nonlocal registered_before_send
            registered_before_send = len(orchestrator._pending_tool_approvals) == 1
            return AsyncMock()

        bot = AsyncMock()
        bot.send_message = AsyncMock(side_effect=fake_send_message)

        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        task = asyncio.ensure_future(request_approval("Bash", {"command": "echo hi"}))
        await asyncio.sleep(0)

        assert registered_before_send is True

        request_id = next(iter(orchestrator._pending_tool_approvals))
        orchestrator._pending_tool_approvals[request_id].future.set_result(True)
        assert await task is True

    async def test_pending_entry_removed_if_send_message_fails(self, orchestrator):
        """A failed send must not leave a dangling pending entry."""
        bot = AsyncMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("network error"))

        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        with pytest.raises(RuntimeError):
            await request_approval("Bash", {"command": "echo hi"})

        assert orchestrator._pending_tool_approvals == {}

    async def test_timeout_allows_when_configured(self, orchestrator):
        """timeout_action='allow' makes an unanswered request resolve to True."""
        orchestrator.settings.interactive_tool_approval_timeout_seconds = 0
        orchestrator.settings.interactive_tool_approval_timeout_action = "allow"
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )

        result = await request_approval("Bash", {"command": "echo hi"})

        assert result is True
        assert orchestrator._pending_tool_approvals == {}
        edit_text_args = bot.send_message.return_value.edit_text.await_args
        assert "auto-allowed" in edit_text_args.args[0].lower()


# ---------------------------------------------------------------------------
# _handle_tool_approval_callback
# ---------------------------------------------------------------------------


class TestHandleToolApprovalCallback:
    def _query(self, data, user_id):
        query = AsyncMock()
        query.data = data
        query.from_user = MagicMock()
        query.from_user.id = user_id
        query.message = AsyncMock()
        query.message.text_html = "⚠️ Claude wants to run <b>Bash</b>"
        return query

    async def test_owner_can_allow(self, orchestrator):
        future: "asyncio.Future[bool]" = asyncio.get_event_loop().create_future()
        orchestrator._pending_tool_approvals["abc123"] = PendingToolApproval(
            user_id=100, future=future
        )

        query = self._query("tapv:allow:abc123", 100)
        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        context.bot_data = {}

        await orchestrator._handle_tool_approval_callback(update, context)

        assert future.result() is True
        query.answer.assert_awaited_once_with("Allowed", show_alert=False)

    async def test_owner_can_deny(self, orchestrator):
        future: "asyncio.Future[bool]" = asyncio.get_event_loop().create_future()
        orchestrator._pending_tool_approvals["abc123"] = PendingToolApproval(
            user_id=100, future=future
        )

        query = self._query("tapv:deny:abc123", 100)
        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        context.bot_data = {}

        await orchestrator._handle_tool_approval_callback(update, context)

        assert future.result() is False
        query.answer.assert_awaited_once_with("Denied", show_alert=False)

    async def test_non_owner_blocked(self, orchestrator):
        future: "asyncio.Future[bool]" = asyncio.get_event_loop().create_future()
        orchestrator._pending_tool_approvals["abc123"] = PendingToolApproval(
            user_id=100, future=future
        )

        query = self._query("tapv:allow:abc123", 999)
        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        context.bot_data = {}

        await orchestrator._handle_tool_approval_callback(update, context)

        assert not future.done()
        query.answer.assert_awaited_once_with(
            "Only the requesting user can respond.", show_alert=True
        )

    async def test_unknown_request_id(self, orchestrator):
        query = self._query("tapv:allow:does-not-exist", 100)
        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        context.bot_data = {}

        await orchestrator._handle_tool_approval_callback(update, context)

        query.answer.assert_awaited_once_with("Already handled.", show_alert=False)

    async def test_double_answer_is_noop(self, orchestrator):
        future: "asyncio.Future[bool]" = asyncio.get_event_loop().create_future()
        future.set_result(True)
        orchestrator._pending_tool_approvals["abc123"] = PendingToolApproval(
            user_id=100, future=future
        )

        query = self._query("tapv:deny:abc123", 100)
        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        context.bot_data = {}

        await orchestrator._handle_tool_approval_callback(update, context)

        # First result stands -- not overwritten by the second (late) click
        assert future.result() is True
        query.answer.assert_awaited_once_with("Already handled.", show_alert=False)


# ---------------------------------------------------------------------------
# "Allow for this session" (roadmap 1.4)
# ---------------------------------------------------------------------------


def _button_rows(bot):
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    return [[b.callback_data for b in row] for row in markup.inline_keyboard]


async def _answer(orchestrator, *, session: bool = False, approved: bool = True):
    request_id = next(iter(orchestrator._pending_tool_approvals))
    pending = orchestrator._pending_tool_approvals[request_id]
    pending.allow_for_session = session
    pending.future.set_result(approved)


class TestAllowForSession:
    async def test_no_session_button_without_grants(self, orchestrator):
        """Callers that pass no grant set keep the two-button prompt."""
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None
        )
        task = asyncio.ensure_future(request_approval("Bash", {"command": "ls"}))
        await asyncio.sleep(0)

        rows = _button_rows(bot)
        assert len(rows) == 1
        assert all(not d.startswith("tapv:session:") for d in rows[0])

        await _answer(orchestrator)
        assert await task is True

    async def test_session_button_names_the_command(self, orchestrator):
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None, grants=set()
        )
        task = asyncio.ensure_future(
            request_approval("Bash", {"command": "git status"})
        )
        await asyncio.sleep(0)

        markup = bot.send_message.await_args.kwargs["reply_markup"]
        session_button = markup.inline_keyboard[1][0]
        assert session_button.callback_data.startswith("tapv:session:")
        assert "git …" in session_button.text

        await _answer(orchestrator)
        await task

    async def test_compound_command_gets_no_session_button(self, orchestrator):
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100, chat_id=555, bot=bot, message_thread_id=None, grants=set()
        )
        task = asyncio.ensure_future(
            request_approval("Bash", {"command": "git status && rm -rf x"})
        )
        await asyncio.sleep(0)

        assert len(_button_rows(bot)) == 1

        await _answer(orchestrator)
        await task

    async def test_session_grant_skips_later_prompts(self, orchestrator):
        grants: set = set()
        on_grant = AsyncMock()
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100,
            chat_id=555,
            bot=bot,
            message_thread_id=None,
            grants=grants,
            on_grant=on_grant,
        )

        task = asyncio.ensure_future(
            request_approval("Bash", {"command": "git status"})
        )
        await asyncio.sleep(0)
        await _answer(orchestrator, session=True)
        assert await task is True

        assert grants == {"Bash(git:*)"}
        on_grant.assert_awaited_once_with("Bash(git:*)")

        # Same command prefix: allowed with no new prompt
        assert await request_approval("Bash", {"command": "git log -3"}) is True
        assert bot.send_message.await_count == 1

        # A different command still prompts
        task = asyncio.ensure_future(request_approval("Bash", {"command": "make"}))
        await asyncio.sleep(0)
        assert bot.send_message.await_count == 2
        await _answer(orchestrator, approved=False)
        assert await task is False
        assert grants == {"Bash(git:*)"}

    async def test_plain_allow_grants_nothing(self, orchestrator):
        grants: set = set()
        on_grant = AsyncMock()
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100,
            chat_id=555,
            bot=bot,
            message_thread_id=None,
            grants=grants,
            on_grant=on_grant,
        )

        task = asyncio.ensure_future(request_approval("Write", {"file_path": "a"}))
        await asyncio.sleep(0)
        await _answer(orchestrator)
        assert await task is True

        assert grants == set()
        on_grant.assert_not_awaited()

    async def test_timeout_auto_allow_grants_nothing(self, orchestrator):
        orchestrator.settings.interactive_tool_approval_timeout_seconds = 0
        orchestrator.settings.interactive_tool_approval_timeout_action = "allow"
        grants: set = set()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100,
            chat_id=555,
            bot=_make_bot(),
            message_thread_id=None,
            grants=grants,
        )

        assert await request_approval("Write", {"file_path": "a"}) is True
        assert grants == set()

    async def test_persist_failure_keeps_the_grant_for_the_run(self, orchestrator):
        grants: set = set()
        on_grant = AsyncMock(side_effect=RuntimeError("db locked"))
        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100,
            chat_id=555,
            bot=bot,
            message_thread_id=None,
            grants=grants,
            on_grant=on_grant,
        )

        task = asyncio.ensure_future(request_approval("Write", {"file_path": "a"}))
        await asyncio.sleep(0)
        await _answer(orchestrator, session=True)

        assert await task is True
        assert grants == {"Write"}

    async def test_session_click_is_recorded(self, orchestrator):
        future: "asyncio.Future[bool]" = asyncio.get_event_loop().create_future()
        pending = PendingToolApproval(user_id=100, future=future)
        orchestrator._pending_tool_approvals["abc123"] = pending

        query = TestHandleToolApprovalCallback()._query("tapv:session:abc123", 100)
        update = MagicMock()
        update.callback_query = query

        await orchestrator._handle_tool_approval_callback(update, MagicMock())

        assert future.result() is True
        assert pending.allow_for_session is True
        query.answer.assert_awaited_once_with(
            "Allowed for this session", show_alert=False
        )
        query.edit_message_text.assert_awaited_once_with(
            "✅ Allowed for this session", reply_markup=None
        )

    async def test_grant_does_not_bypass_path_validation(self, orchestrator, tmp_path):
        """A session grant for Write skips the prompt, never the boundary check.

        This is why grants live in the bot and are not CLI allow rules: the
        approval callback only runs after can_use_tool's checks have passed.
        """
        from claude_agent_sdk import (
            PermissionResultAllow,
            PermissionResultDeny,
            ToolPermissionContext,
        )

        from src.claude.sdk_integration import _make_can_use_tool_callback
        from src.security.validators import SecurityValidator

        bot = _make_bot()
        request_approval = orchestrator._make_tool_approval_callback(
            user_id=100,
            chat_id=555,
            bot=bot,
            message_thread_id=None,
            grants={"Write"},
        )
        can_use_tool = _make_can_use_tool_callback(
            security_validator=SecurityValidator(tmp_path),
            working_directory=tmp_path,
            approved_directory=tmp_path,
            approval_callback=request_approval,
            approval_tool_names=frozenset({"Write"}),
        )
        ctx = ToolPermissionContext(signal=None, suggestions=[])

        inside = await can_use_tool(
            "Write", {"file_path": str(tmp_path / "ok.py"), "content": ""}, ctx
        )
        outside = await can_use_tool(
            "Write", {"file_path": "/etc/evil.py", "content": ""}, ctx
        )

        assert isinstance(inside, PermissionResultAllow)
        assert isinstance(outside, PermissionResultDeny)
        bot.send_message.assert_not_awaited()


class TestSessionGrantStorageHelpers:
    async def test_load_returns_stored_rules(self):
        storage = MagicMock()
        storage.tool_grants.get_rules = AsyncMock(return_value=["Write"])
        rules = await MessageOrchestrator._load_session_grants(storage, "s1")
        assert rules == {"Write"}
        storage.tool_grants.get_rules.assert_awaited_once_with("s1")

    async def test_load_without_session_or_storage_is_empty(self):
        storage = MagicMock()
        storage.tool_grants.get_rules = AsyncMock(return_value=["Write"])
        assert await MessageOrchestrator._load_session_grants(storage, None) == set()
        assert await MessageOrchestrator._load_session_grants(None, "s1") == set()
        storage.tool_grants.get_rules.assert_not_awaited()

    async def test_load_failure_is_empty(self):
        storage = MagicMock()
        storage.tool_grants.get_rules = AsyncMock(side_effect=RuntimeError("boom"))
        assert await MessageOrchestrator._load_session_grants(storage, "s1") == set()

    async def test_save_writes_under_final_session_id(self):
        storage = MagicMock()
        storage.tool_grants.add_rules = AsyncMock()
        await MessageOrchestrator._save_session_grants(
            storage, "s2", 100, {"Write", "Bash(git:*)"}
        )
        storage.tool_grants.add_rules.assert_awaited_once_with(
            "s2", 100, ["Bash(git:*)", "Write"]
        )

    async def test_save_skips_empty_and_swallows_errors(self):
        storage = MagicMock()
        storage.tool_grants.add_rules = AsyncMock(side_effect=RuntimeError("boom"))
        await MessageOrchestrator._save_session_grants(storage, "s2", 100, set())
        storage.tool_grants.add_rules.assert_not_awaited()
        await MessageOrchestrator._save_session_grants(storage, "s2", 100, {"Write"})
