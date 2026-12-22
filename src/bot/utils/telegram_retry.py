"""Retry helpers for transient Telegram transport failures."""

import asyncio
from datetime import timedelta
from typing import Any, Awaitable, Callable, Optional, TypeVar

import httpx
import structlog
from telegram import Message
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

logger = structlog.get_logger()

T = TypeVar("T")

# httpx failures that happen before any byte of the request reaches Telegram.
# PTB wraps them in NetworkError/TimedOut and keeps the original as
# ``__cause__``. Anything else -- a read timeout, a dropped connection while
# waiting for the response -- may mean Telegram already accepted the request,
# so resending a message would post it twice.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Upper bound on a flood-control wait: a reply held for longer than this is
# better reported as failed than delivered minutes late.
MAX_RETRY_AFTER_SECONDS = 30.0


def _retry_after_seconds(exc: RetryAfter) -> float:
    value = exc.retry_after
    if isinstance(value, timedelta):
        return value.total_seconds()
    return float(value)


def _was_not_sent(exc: NetworkError) -> bool:
    """Whether the request certainly never reached Telegram."""
    if isinstance(exc, BadRequest):
        return False
    if isinstance(exc.__cause__, _NOT_SENT_ERRORS):
        return True
    # PTB raises the pool-timeout TimedOut with a message and, depending on
    # the version, without chaining the httpx error.
    return "Request was *not* sent" in str(exc)


async def retry_telegram_network(
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.5,
) -> T:
    """Run a Telegram request again when it certainly was not delivered.

    Retried: connection failures and pool timeouts (the request never left
    the bot) and ``RetryAfter`` flood control up to
    ``MAX_RETRY_AFTER_SECONDS`` (Telegram refused it). Not retried: read
    timeouts and other transport errors after the request was sent, since
    Telegram may have accepted it and a resend would duplicate the message,
    and ``BadRequest``, which inherits from ``NetworkError`` in PTB but is a
    permanent problem (for example invalid HTML).
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if base_delay < 0:
        raise ValueError("base_delay must not be negative")

    for attempt in range(max_attempts):
        try:
            return await operation()
        except RetryAfter as exc:
            delay = _retry_after_seconds(exc)
            if attempt == max_attempts - 1 or delay > MAX_RETRY_AFTER_SECONDS:
                raise
            error: TelegramError = exc
        except NetworkError as exc:
            if attempt == max_attempts - 1 or not _was_not_sent(exc):
                raise
            delay = base_delay * (2**attempt)
            error = exc

        logger.warning(
            "Telegram request not delivered, retrying",
            attempt=attempt + 1,
            max_attempts=max_attempts,
            delay_seconds=delay,
            error_type=type(error).__name__,
        )
        await asyncio.sleep(delay)

    raise AssertionError("Telegram retry loop exited unexpectedly")


async def send_reply_chunk(
    message: Message,
    text: str,
    *,
    parse_mode: Optional[str],
    reply_markup: Any = None,
    reply_to_message_id: Optional[int] = None,
) -> bool:
    """Send one chunk of a Claude reply, falling back as far as needed.

    Tries the formatted text, then plain text, then a short notice that the
    chunk could not be delivered. A failure never escapes, so one bad chunk
    does not drop the rest of the reply. Returns whether the chunk's text was
    delivered.
    """

    def send(body: str, mode: Optional[str]) -> Awaitable[Message]:
        return message.reply_text(
            body,
            parse_mode=mode,
            reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
        )

    try:
        await retry_telegram_network(lambda: send(text, parse_mode))
        return True
    except Exception as send_err:
        logger.warning(
            "Failed to send formatted response, retrying as plain text",
            error=str(send_err),
            error_type=type(send_err).__name__,
        )
        if not isinstance(send_err, BadRequest):
            # The formatting was fine; a plain resend would fail the same way,
            # and after an ambiguous transport error it could post the chunk
            # twice. Go straight to the notice.
            failure: Exception = send_err
        else:
            try:
                await retry_telegram_network(lambda: send(text, None))
                return True
            except Exception as plain_err:
                failure = plain_err

    error_text = str(failure)[:150]
    logger.error(
        "Failed to deliver response chunk",
        error=error_text,
        error_type=type(failure).__name__,
    )
    try:
        await retry_telegram_network(
            lambda: message.reply_text(
                f"Failed to deliver part of the response "
                f"(Telegram error: {error_text}). Please try again.",
                reply_to_message_id=reply_to_message_id,
            )
        )
    except Exception:
        logger.exception("Failed to send delivery-failure notice")
    return False
