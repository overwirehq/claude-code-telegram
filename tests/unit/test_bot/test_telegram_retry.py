"""Tests for transient Telegram request retries."""

from datetime import timedelta
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from src.bot.utils import telegram_retry
from src.bot.utils.telegram_retry import retry_telegram_network, send_reply_chunk


def _wrapped(error: Exception, cause: BaseException) -> Exception:
    """Build a PTB error chained to its httpx cause, as PTB raises it."""
    error.__cause__ = cause
    return error


def _connect_failed() -> Exception:
    return _wrapped(
        NetworkError("httpx.ConnectError: refused"), httpx.ConnectError("refused")
    )


def _read_timed_out() -> Exception:
    return _wrapped(TimedOut(), httpx.ReadTimeout("no response"))


@pytest.fixture
def sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(telegram_retry.asyncio, "sleep", mock)
    return mock


# --------------------------------------------------------------------------
# retry_telegram_network
# --------------------------------------------------------------------------


async def test_retries_requests_that_never_reached_telegram(sleep: AsyncMock) -> None:
    operation = AsyncMock(
        side_effect=[
            _connect_failed(),
            _wrapped(TimedOut(), httpx.ConnectTimeout("slow")),
            "sent",
        ]
    )

    assert await retry_telegram_network(operation) == "sent"
    assert operation.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [0.5, 1.0]


async def test_retries_pool_timeout_reported_by_message_only(sleep: AsyncMock) -> None:
    pool_timeout = TimedOut("Pool timeout: ... Request was *not* sent to Telegram.")
    operation = AsyncMock(side_effect=[pool_timeout, "sent"])

    assert await retry_telegram_network(operation) == "sent"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_read_timed_out(), id="read-timeout"),
        pytest.param(TimedOut(), id="timeout-without-cause"),
        pytest.param(
            _wrapped(
                NetworkError("httpx.RemoteProtocolError"),
                httpx.RemoteProtocolError("closed"),
            ),
            id="connection-dropped-mid-response",
        ),
    ],
)
async def test_does_not_resend_a_request_telegram_may_have_accepted(
    sleep: AsyncMock, error: Exception
) -> None:
    """Retrying here could post the same reply twice (#242 review)."""
    operation = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await retry_telegram_network(operation)

    operation.assert_awaited_once()
    sleep.assert_not_awaited()


async def test_does_not_retry_bad_request(sleep: AsyncMock) -> None:
    operation = AsyncMock(side_effect=BadRequest("invalid HTML"))

    with pytest.raises(BadRequest, match="invalid HTML"):
        await retry_telegram_network(operation)

    operation.assert_awaited_once()


async def test_waits_out_flood_control(sleep: AsyncMock) -> None:
    operation = AsyncMock(side_effect=[RetryAfter(timedelta(seconds=3)), "sent"])

    assert await retry_telegram_network(operation) == "sent"
    assert [call.args[0] for call in sleep.await_args_list] == [3.0]


async def test_gives_up_on_a_long_flood_control_wait(sleep: AsyncMock) -> None:
    operation = AsyncMock(side_effect=RetryAfter(timedelta(minutes=5)))

    with pytest.raises(RetryAfter):
        await retry_telegram_network(operation)

    sleep.assert_not_awaited()


async def test_raises_after_retry_budget_is_exhausted(sleep: AsyncMock) -> None:
    operation = AsyncMock(side_effect=_connect_failed())

    with pytest.raises(NetworkError, match="ConnectError"):
        await retry_telegram_network(operation)

    assert operation.await_count == 3
    assert sleep.await_count == 2


# --------------------------------------------------------------------------
# send_reply_chunk
# --------------------------------------------------------------------------


def _message(*outcomes: Any) -> MagicMock:
    message = MagicMock()
    message.reply_text = AsyncMock(side_effect=list(outcomes))
    return message


def _sent(message: MagicMock) -> List[Any]:
    return [
        (call.args[0], call.kwargs.get("parse_mode"))
        for call in message.reply_text.await_args_list
    ]


async def test_chunk_sent_formatted(sleep: AsyncMock) -> None:
    message = _message(None)

    assert await send_reply_chunk(message, "<b>hi</b>", parse_mode="HTML")
    assert _sent(message) == [("<b>hi</b>", "HTML")]


async def test_bad_formatting_falls_back_to_plain_text(sleep: AsyncMock) -> None:
    message = _message(BadRequest("can't parse entities"), None)

    assert await send_reply_chunk(message, "<b>hi", parse_mode="HTML")
    assert _sent(message) == [("<b>hi", "HTML"), ("<b>hi", None)]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(Forbidden("bot was blocked"), id="forbidden"),
        pytest.param(RetryAfter(timedelta(minutes=5)), id="long-flood-control"),
        pytest.param(_read_timed_out(), id="ambiguous-timeout"),
    ],
)
async def test_other_send_failures_report_instead_of_raising(
    sleep: AsyncMock, error: Exception
) -> None:
    """A failed chunk is reported and the caller carries on (#242 review)."""
    message = _message(error, None)

    assert not await send_reply_chunk(message, "hi", parse_mode="HTML")

    texts = [text for text, _ in _sent(message)]
    assert texts[0] == "hi"
    # No plain-text resend: the formatting was not the problem, and after an
    # ambiguous timeout a resend could duplicate the chunk.
    assert texts[1:] == [texts[1]]
    assert texts[1].startswith("Failed to deliver part of the response")


async def test_plain_text_failure_reports_the_error(sleep: AsyncMock) -> None:
    message = _message(BadRequest("bad html"), BadRequest("message is too long"), None)

    assert not await send_reply_chunk(
        message, "hi", parse_mode="HTML", reply_to_message_id=7
    )

    notice = message.reply_text.await_args_list[-1]
    assert "message is too long" in notice.args[0]
    assert notice.kwargs["reply_to_message_id"] == 7


async def test_notice_failure_is_swallowed(sleep: AsyncMock) -> None:
    message = _message(Forbidden("blocked"), Forbidden("blocked"), Forbidden("blocked"))

    assert not await send_reply_chunk(message, "hi", parse_mode=None)
