"""Selective-concurrency update processor for PTB.

Regular updates (messages, commands) process sequentially -- one at a time.
Priority callbacks (stop:*, tapv:*, askq:*) and a typed answer to an open
AskUserQuestion bypass the queue and run immediately so they can interrupt
or unblock the currently-running handler.
"""

import asyncio
from typing import Any, Awaitable, Callable, Optional

from telegram import Update
from telegram.ext._baseupdateprocessor import BaseUpdateProcessor


class StopAwareUpdateProcessor(BaseUpdateProcessor):
    """Update processor that lets priority callbacks bypass sequential processing.

    PTB calls ``process_update(update, coroutine)`` for every incoming update.
    The base class holds a semaphore (max 256) then calls our
    ``do_process_update()``.

    For priority callbacks (``stop:*``, ``tapv:*``): we just ``await coroutine``
    -- runs immediately.
    For everything else: we acquire ``_sequential_lock`` first -- only one
    runs at a time.

    A stop callback arrives while a text handler holds the lock -> stop
    callback runs concurrently -> fires the ``asyncio.Event`` -> the watcher
    task inside ``execute_command()`` calls ``client.interrupt()`` -> Claude
    stops -> ``run_command()`` returns -> handler finishes -> lock released.

    A tool-approval callback (``tapv:*``) arrives while a text handler holds
    the lock, awaiting that same user's Allow/Deny click -> it must run
    concurrently too, or it would deadlock waiting behind itself. The same
    holds for an AskUserQuestion button (``askq:*``) and for a text message
    that answers an open question.

    A typed answer is *claimed* when it arrives (``claim_message``), not
    when its handler runs: the handler only gets to it after the middleware,
    so checking "is a question open?" on arrival would let a second message
    sent right behind the answer skip the lock too, find the question closed
    and start a run alongside the one that asked. Only one message holds the
    claim; the rest queue as usual. ``release_message`` drops the claim once
    the handler is done with it (or the middleware rejected the update), so
    an unused claim never keeps the question to itself.
    """

    _PRIORITY_PREFIXES = ("stop:", "tapv:", "askq:")

    def __init__(
        self,
        claim_message: Optional[Callable[[object], bool]] = None,
        release_message: Optional[Callable[[object], None]] = None,
        sequential_lock: Optional[asyncio.Lock] = None,
    ) -> None:
        # High limit so priority callbacks are never blocked by semaphore
        super().__init__(max_concurrent_updates=256)
        self._sequential_lock = sequential_lock or asyncio.Lock()
        self._claim_message = claim_message
        self._release_message = release_message

    @classmethod
    def _is_priority_callback(cls, update: object) -> bool:
        """Return True if the update is a priority callback query."""
        if not isinstance(update, Update):
            return False
        cb = update.callback_query
        return (
            cb is not None
            and cb.data is not None
            and cb.data.startswith(cls._PRIORITY_PREFIXES)
        )

    async def do_process_update(
        self,
        update: object,
        coroutine: Awaitable[Any],
    ) -> None:
        """Process an update, applying sequential lock for non-priority updates."""
        if self._is_priority_callback(update):
            # Run immediately -- no sequential lock
            await coroutine
        elif self._claim_message is not None and self._claim_message(update):
            try:
                await coroutine
            finally:
                if self._release_message is not None:
                    self._release_message(update)
        else:
            # One at a time for everything else
            async with self._sequential_lock:
                await coroutine

    async def initialize(self) -> None:
        """Initialize the processor (no-op)."""

    async def shutdown(self) -> None:
        """Shutdown the processor (no-op)."""
