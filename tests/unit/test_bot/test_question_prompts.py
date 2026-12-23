"""Tests for answering AskUserQuestion from Telegram (roadmap 1.1)."""

import asyncio
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Update

from src.bot.question_prompts import QuestionPrompter
from src.bot.update_processor import StopAwareUpdateProcessor

CHAT, USER, OTHER_USER = 100, 7, 8

SINGLE = {
    "question": "Which database?",
    "header": "Database",
    "options": [
        {"label": "Postgres", "description": "Production <default>"},
        {"label": "SQLite"},
    ],
    "multiSelect": False,
}
MULTI = {
    "question": "Which features?",
    "header": "Features",
    "options": [{"label": "Auth"}, {"label": "Billing"}, {"label": "Search"}],
    "multiSelect": True,
}
OPEN = {"question": "What should the service be called?", "header": "Name"}


class FakeBot:
    """Records sent questions; each message's edit_text is an AsyncMock."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.messages: List[MagicMock] = []
        self.new_question = asyncio.Event()

    async def send_message(self, **kwargs: Any) -> MagicMock:
        self.sent.append(kwargs)
        message = MagicMock()
        message.edit_text = AsyncMock()
        self.messages.append(message)
        self.new_question.set()
        return message

    async def next_question(self) -> Dict[str, Any]:
        await asyncio.wait_for(self.new_question.wait(), timeout=2)
        self.new_question.clear()
        return self.sent[-1]


def _buttons(sent: Dict[str, Any]) -> Dict[str, str]:
    return {
        button.text: button.callback_data
        for row in sent["reply_markup"].inline_keyboard
        for button in row
    }


def _press(data: str, user_id: int = USER) -> MagicMock:
    update = MagicMock()
    update.callback_query.data = data
    update.callback_query.from_user.id = user_id
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_reply_markup = AsyncMock()
    return update


_update_ids = iter(range(1, 1_000_000))


def _typed(
    text: str, user_id: int = USER, chat_id: int = CHAT, thread: Optional[int] = None
) -> MagicMock:
    update = MagicMock(spec=Update)
    update.update_id = next(_update_ids)
    update.callback_query = None
    update.message.text = text
    update.message.chat.id = chat_id
    update.message.message_thread_id = thread
    update.effective_user.id = user_id
    return update


def _start(
    prompter: QuestionPrompter,
    bot: FakeBot,
    questions: List[Dict[str, Any]],
    interrupt_event: Optional[asyncio.Event] = None,
) -> "asyncio.Task[Optional[Dict[str, str]]]":
    return asyncio.ensure_future(
        prompter.ask(
            questions,
            bot=bot,
            user_id=USER,
            chat_id=CHAT,
            message_thread_id=None,
            interrupt_event=interrupt_event,
        )
    )


@pytest.fixture
def prompter() -> QuestionPrompter:
    return QuestionPrompter(timeout_seconds=5)


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


async def test_single_select_resolves_on_tap(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [SINGLE])
    sent = await bot.next_question()

    assert "Which database?" in sent["text"]
    assert "Production &lt;default&gt;" in sent["text"]  # model text is escaped
    buttons = _buttons(sent)
    assert set(buttons) == {"Postgres", "SQLite", "✏️ Other…", "🤷 Let Claude decide"}

    await prompter.handle_callback(_press(buttons["SQLite"]), MagicMock())

    assert await task == {"Which database?": "SQLite"}
    final = bot.messages[0].edit_text.await_args
    assert "✅ <b>SQLite</b>" in final.args[0]
    assert final.kwargs["reply_markup"] is None


async def test_multi_select_toggles_and_joins_with_commas(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [MULTI])
    buttons = _buttons(await bot.next_question())
    search, auth = buttons["◻️ Search"], buttons["◻️ Auth"]
    done = buttons["Done ✓"]

    # Done with nothing picked is refused, not taken as an empty answer.
    refused = _press(done)
    await prompter.handle_callback(refused, MagicMock())
    assert "at least one" in refused.callback_query.answer.await_args.args[0]
    assert not task.done()

    for data in (search, auth, search, search):
        press = _press(data)
        await prompter.handle_callback(press, MagicMock())
    keyboard = press.callback_query.edit_message_reply_markup.await_args.kwargs[
        "reply_markup"
    ]
    labels = [b.text for row in keyboard.inline_keyboard for b in row]
    assert "☑️ Auth" in labels and "☑️ Search" in labels and "◻️ Billing" in labels

    await prompter.handle_callback(_press(done), MagicMock())
    # Options keep their listed order, not the order they were tapped.
    assert await task == {"Which features?": "Auth, Search"}


async def test_typed_message_answers_the_open_question(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [SINGLE])
    await bot.next_question()

    assert not prompter.is_answer(_typed("/new"))
    assert not prompter.is_answer(_typed("hi", user_id=OTHER_USER))
    assert not prompter.is_answer(_typed("hi", chat_id=CHAT + 1))
    assert not prompter.is_answer(_typed("hi", thread=5))

    reply = _typed("MySQL, please\nversion 8")
    assert prompter.is_answer(reply)
    assert prompter.take_answer(reply)

    assert await task == {"Which database?": "MySQL, please\nversion 8"}
    assert not prompter.is_answer(_typed("later message"))
    assert not prompter.take_answer(_typed("later message"))


async def test_question_without_options_waits_for_text(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [OPEN])
    sent = await bot.next_question()

    assert "Send your answer as a message" in sent["text"]
    assert set(_buttons(sent)) == {"🤷 Let Claude decide"}

    prompter.take_answer(_typed("billing-api"))
    assert await task == {"What should the service be called?": "billing-api"}


async def test_several_questions_are_asked_in_turn(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [SINGLE, MULTI])

    first = await bot.next_question()
    assert "(1/2)" in first["text"]
    await prompter.handle_callback(_press(_buttons(first)["Postgres"]), MagicMock())

    second = await bot.next_question()
    assert "(2/2)" in second["text"]
    await prompter.handle_callback(_press(_buttons(second)["◻️ Billing"]), MagicMock())
    await prompter.handle_callback(_press(_buttons(second)["Done ✓"]), MagicMock())

    assert await task == {"Which database?": "Postgres", "Which features?": "Billing"}


async def test_let_claude_decide_leaves_everything_unanswered(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [SINGLE, MULTI])
    first = await bot.next_question()

    await prompter.handle_callback(
        _press(_buttons(first)["🤷 Let Claude decide"]), MagicMock()
    )

    assert await task is None
    assert len(bot.sent) == 1  # the second question is never asked
    assert "Left to Claude" in bot.messages[0].edit_text.await_args.args[0]


async def test_only_the_asked_user_can_answer(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    task = _start(prompter, bot, [SINGLE])
    buttons = _buttons(await bot.next_question())

    stranger = _press(buttons["Postgres"], user_id=OTHER_USER)
    await prompter.handle_callback(stranger, MagicMock())
    assert stranger.callback_query.answer.await_args.kwargs["show_alert"] is True
    assert not task.done()

    await prompter.handle_callback(_press(buttons["Postgres"]), MagicMock())
    assert await task == {"Which database?": "Postgres"}

    late = _press(buttons["SQLite"])
    await prompter.handle_callback(late, MagicMock())
    assert "closed" in late.callback_query.answer.await_args.args[0]


async def test_timeout_leaves_the_question_to_claude(bot: FakeBot) -> None:
    prompter = QuestionPrompter(timeout_seconds=0.05)

    assert await _start(prompter, bot, [SINGLE]) is None
    assert "No answer in time" in bot.messages[0].edit_text.await_args.args[0]
    assert not prompter.is_answer(_typed("too late"))


async def test_stop_button_ends_the_wait(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    interrupt = asyncio.Event()
    task = _start(prompter, bot, [SINGLE], interrupt_event=interrupt)
    await bot.next_question()

    interrupt.set()

    assert await task is None
    assert "Stopped" in bot.messages[0].edit_text.await_args.args[0]


async def test_failed_send_propagates_and_cleans_up(prompter: QuestionPrompter) -> None:
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("network down"))

    with pytest.raises(RuntimeError):
        await _start(prompter, bot, [SINGLE])
    assert not prompter.is_answer(_typed("hello"))


async def test_long_option_labels_are_clipped_on_buttons(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    long_label = "x" * 200
    task = _start(
        prompter, bot, [{"question": "Pick", "options": [{"label": long_label}]}]
    )
    buttons = _buttons(await bot.next_question())

    clipped = next(text for text in buttons if text.startswith("x"))
    assert len(clipped) <= 48
    await prompter.handle_callback(_press(buttons[clipped]), MagicMock())
    # The answer is the full label, not the clipped button text.
    assert await task == {"Pick": long_label}


# --------------------------------------------------------------------------
# Update processor: answers must not queue behind the run that asked
# --------------------------------------------------------------------------


async def test_answers_bypass_the_sequential_lock() -> None:
    def message_update() -> MagicMock:
        update = MagicMock(spec=Update)
        update.callback_query = None
        return update

    answer, other = message_update(), message_update()
    processor = StopAwareUpdateProcessor(claim_message=lambda u: u is answer)
    release = asyncio.Event()

    async def run_holding_the_lock() -> None:
        await release.wait()

    asked = asyncio.ensure_future(
        processor.do_process_update(other, run_holding_the_lock())
    )
    for _ in range(3):
        await asyncio.sleep(0)
    assert processor._sequential_lock.locked()

    reached = asyncio.Event()

    async def handle_answer() -> None:
        reached.set()

    await asyncio.wait_for(processor.do_process_update(answer, handle_answer()), 1)
    assert reached.is_set()

    # Anything else still queues behind the run.
    queued = asyncio.ensure_future(
        processor.do_process_update(message_update(), handle_answer())
    )
    await asyncio.sleep(0.01)
    assert not queued.done()

    release.set()
    await asyncio.wait_for(asyncio.gather(asked, queued), 1)


def test_askq_buttons_are_priority_callbacks() -> None:
    update = MagicMock(spec=Update)
    update.callback_query.data = "askq:abc:o1"
    assert StopAwareUpdateProcessor._is_priority_callback(update)


async def test_back_to_back_texts_do_not_start_a_concurrent_run(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    """Two texts sent close together: one answers, the other queues.

    Regression for the race where both were waved past the lock on arrival,
    and the second, finding the question answered, started a new run
    alongside the one that asked.
    """
    lock = asyncio.Lock()
    processor = StopAwareUpdateProcessor(
        claim_message=prompter.claim_answer,
        release_message=prompter.release_answer,
        sequential_lock=lock,
    )
    active = 0
    peak = 0
    new_runs: List[str] = []

    async def run(text: str, release: asyncio.Event) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        new_runs.append(text)
        try:
            await release.wait()
        finally:
            active -= 1

    async def handler(update: MagicMock) -> None:
        # What agentic_text does, behind some middleware delay.
        await asyncio.sleep(0.01)
        skipped_lock = prompter.holds_claim(update)
        if prompter.take_answer(update):
            return
        done = asyncio.Event()
        done.set()
        if skipped_lock:
            async with lock:
                await run(update.message.text, done)
        else:
            await run(update.message.text, done)

    # The run that asks holds the lock until its question is answered.
    finish_asking_run = asyncio.Event()

    async def asking_run() -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            assert await prompter.ask(
                [OPEN], bot=bot, user_id=USER, chat_id=CHAT, message_thread_id=None
            ) == {OPEN["question"]: "part one"}
            await finish_asking_run.wait()
        finally:
            active -= 1

    first_prompt = MagicMock(spec=Update)
    first_prompt.callback_query = None
    asking = asyncio.ensure_future(
        processor.do_process_update(first_prompt, asking_run())
    )
    await bot.next_question()

    answer, follow_up = _typed("part one"), _typed("part two")
    handled = [
        asyncio.ensure_future(processor.do_process_update(u, handler(u)))
        for u in (answer, follow_up)
    ]
    await asyncio.sleep(0.05)

    # The follow-up waits behind the run instead of running beside it.
    assert new_runs == []
    assert not handled[1].done()
    assert peak == 1

    finish_asking_run.set()
    await asyncio.wait_for(asyncio.gather(asking, *handled), 1)
    assert new_runs == ["part two"]
    assert peak == 1


async def test_claim_is_released_when_the_answer_is_not_used(
    prompter: QuestionPrompter, bot: FakeBot
) -> None:
    """A claimed message the middleware drops must not keep the question."""
    task = _start(prompter, bot, [OPEN])
    await bot.next_question()

    dropped, retry = _typed("rejected"), _typed("billing-api")
    assert prompter.claim_answer(dropped)
    assert not prompter.claim_answer(retry)
    assert not prompter.take_answer(retry)

    prompter.release_answer(dropped)
    assert prompter.claim_answer(retry)
    assert prompter.take_answer(retry)
    assert await task == {OPEN["question"]: "billing-api"}
    # Taking the answer frees the claim for the next question.
    assert not prompter.holds_claim(retry)


async def test_claim_that_finds_the_question_closed_runs_under_the_lock() -> None:
    """agentic_text queues a claimed message whose question has closed."""
    from src.bot.orchestrator import MessageOrchestrator

    settings = MagicMock()
    settings.ask_user_question_timeout_seconds = 5
    orchestrator = MessageOrchestrator(settings, {})
    update = _typed("hello")
    seen_locked: List[bool] = []

    async def fake_run(update: Any, context: Any) -> None:
        seen_locked.append(orchestrator.sequential_lock.locked())

    orchestrator._agentic_text_run = fake_run
    orchestrator.questions._claims[(CHAT, None, USER)] = update.update_id

    await orchestrator.agentic_text(update, MagicMock())
    assert seen_locked == [True]

    orchestrator.questions._claims.clear()
    await orchestrator.agentic_text(_typed("plain"), MagicMock())
    assert seen_locked == [True, False]
