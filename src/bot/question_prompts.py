"""Answer Claude's questions and review its plans from Telegram.

Roadmap items 1.1 (``AskUserQuestion``) and 1.2 (plan approval through
``ExitPlanMode``).

Each question is posted as its own message with one inline button per option.
Single-select questions resolve on the first tap; multi-select questions
toggle checkmarks and finish with "Done". While a question is open, any plain
text the user sends in the same chat (and topic) is taken as a typed answer,
which is what the "Other…" button asks for. "Let Claude decide", a timeout,
or the Stop button leave the questions unanswered, and Claude is told to
proceed on its own judgment.

Button presses (``askq:``) and typed answers bypass the sequential update
lock (see ``StopAwareUpdateProcessor``): the run that asked is holding it.
A typed answer is claimed when it arrives (``claim_answer``), so only one
message per open question skips the lock; one sent right behind it queues.

A plan is posted in full, followed by a prompt with "Approve" and "Cancel";
a message sent while the prompt is open is revision feedback.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..claude.sdk_integration import PlanDecision
from .utils.html_format import escape_html, markdown_to_telegram_html

logger = structlog.get_logger()

CALLBACK_PREFIX = "askq:"

# Telegram caps a message at 4096 characters and a button label at 64 bytes
# in practice; questions come from the model, so bound what we render.
_MAX_QUESTION_CHARS = 1500
_MAX_DESCRIPTION_CHARS = 300
_MAX_BUTTON_CHARS = 48
_MAX_TYPED_ANSWER_CHARS = 2000

# (chat id, topic id, user id): where a typed answer has to come from.
_ReplyKey = Tuple[int, Optional[int], int]


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Markdown per plan message, leaving room for HTML tags under Telegram's
# 4096-character limit.
_PLAN_CHUNK_CHARS = 3000


def _plan_chunks(markdown: str, limit: int = _PLAN_CHUNK_CHARS) -> List[str]:
    """Split a plan into message-sized Markdown chunks on line boundaries.

    A code fence open at a split is closed at the end of one chunk and
    reopened at the start of the next, so each chunk renders on its own.
    Lines longer than ``limit`` are hard-wrapped.
    """
    lines: List[str] = []
    for line in markdown.splitlines():
        while len(line) > limit:
            lines.append(line[:limit])
            line = line[limit:]
        lines.append(line)

    chunks: List[str] = []
    current: List[str] = []
    size = 0
    fence: Optional[str] = None  # the opening fence line while inside one
    for line in lines:
        if current and size + len(line) + 1 > limit:
            if fence is not None:
                current.append("```")
            chunks.append("\n".join(current))
            current = [fence] if fence is not None else []
            size = len(fence) + 1 if fence is not None else 0
        current.append(line)
        size += len(line) + 1
        if line.lstrip().startswith("```"):
            fence = None if fence is not None else line.strip()
    if current:
        chunks.append("\n".join(current))
    return chunks


@dataclass
class _Answer:
    text: str
    typed: bool = False


@dataclass
class _PendingQuestion:
    user_id: int
    reply_key: _ReplyKey
    labels: List[str]
    multi_select: bool
    future: "asyncio.Future[Optional[_Answer]]"
    selected: Set[int] = field(default_factory=set)
    kind: str = "question"  # or "plan"


_PLAN_APPROVE, _PLAN_CANCEL = "✅ Approve", "❌ Cancel"

# Status line for a prompt closed without an answer, by prompt kind.
_OUTCOMES = {
    "question": {
        "skipped": "🤷 Left to Claude",
        "stopped": "⏹ Stopped",
        "timeout": "⏱ No answer in time — left to Claude",
    },
    "plan": {
        "skipped": "❌ Cancelled",
        "stopped": "⏹ Stopped",
        "timeout": "⏱ No answer in time — plan cancelled, nothing was changed",
    },
}


class QuestionPrompter:
    """Posts AskUserQuestion questions and collects the user's answers."""

    def __init__(
        self, timeout_seconds: float, plan_timeout_seconds: Optional[float] = None
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.plan_timeout_seconds = plan_timeout_seconds or timeout_seconds
        self._pending: Dict[str, _PendingQuestion] = {}
        self._by_reply_key: Dict[_ReplyKey, str] = {}
        # Reply key -> update_id of the message that claimed the open
        # question on arrival and is on its way to take_answer().
        self._claims: Dict[_ReplyKey, object] = {}

    # ------------------------------------------------------------------
    # Asking
    # ------------------------------------------------------------------

    async def ask(
        self,
        questions: List[Dict[str, Any]],
        *,
        bot: Any,
        user_id: int,
        chat_id: int,
        message_thread_id: Optional[int],
        interrupt_event: Optional[asyncio.Event] = None,
    ) -> Optional[Dict[str, str]]:
        """Ask each question in turn and return the answers.

        Answers are keyed by question text; multi-select answers are joined
        with ", ", the format the CLI documents. Returns None as soon as one
        question goes unanswered: the CLI has no notion of a partial answer.
        """
        answers: Dict[str, str] = {}
        for index, question in enumerate(questions):
            answer = await self._ask_one(
                question,
                position=(index + 1, len(questions)),
                bot=bot,
                reply_key=(chat_id, message_thread_id, user_id),
                interrupt_event=interrupt_event,
            )
            if answer is None:
                return None
            answers[str(question["question"])] = answer
        return answers

    async def _ask_one(
        self,
        question: Dict[str, Any],
        *,
        position: Tuple[int, int],
        bot: Any,
        reply_key: _ReplyKey,
        interrupt_event: Optional[asyncio.Event],
    ) -> Optional[str]:
        options = [
            option
            for option in question.get("options") or []
            if isinstance(option, dict) and option.get("label")
        ]
        pending = _PendingQuestion(
            user_id=reply_key[2],
            reply_key=reply_key,
            labels=[str(option["label"]) for option in options],
            multi_select=bool(question.get("multiSelect")) and bool(options),
            future=asyncio.get_running_loop().create_future(),
        )
        text = self._render(question, options, position)
        answer, footer = await self._prompt(
            bot, text, pending, interrupt_event, self.timeout_seconds
        )
        return answer.text if answer is not None else None

    async def review_plan(
        self,
        plan: str,
        *,
        bot: Any,
        user_id: int,
        chat_id: int,
        message_thread_id: Optional[int],
        interrupt_event: Optional[asyncio.Event] = None,
    ) -> Optional[PlanDecision]:
        """Show Claude's plan and return the user's verdict.

        The plan is sent in full (split across messages as needed), then a
        prompt with Approve and Cancel. A message sent while the prompt is
        open is revision feedback. Returns None on timeout or Stop.
        """
        reply_key = (chat_id, message_thread_id, user_id)
        body = plan.strip() or "_(Claude submitted an empty plan.)_"
        for chunk in _plan_chunks("📋 **Claude's plan**\n\n" + body):
            await bot.send_message(
                chat_id=chat_id,
                text=markdown_to_telegram_html(chunk),
                parse_mode="HTML",
                message_thread_id=message_thread_id,
            )

        pending = _PendingQuestion(
            user_id=user_id,
            reply_key=reply_key,
            labels=[_PLAN_APPROVE, _PLAN_CANCEL],
            multi_select=False,
            future=asyncio.get_running_loop().create_future(),
            kind="plan",
        )
        text = (
            "📋 <b>Approve this plan?</b>\n"
            "Claude has not changed anything yet. Approve to let it carry the "
            "plan out, or <b>send a message</b> describing what to change."
        )
        answer, _ = await self._prompt(
            bot, text, pending, interrupt_event, self.plan_timeout_seconds
        )
        if answer is None:
            # Timeout or Stop; a Cancel tap resolves as None too ("skip").
            return None if pending.future.cancelled() else PlanDecision("cancel")
        if answer.typed:
            return PlanDecision("revise", answer.text)
        if answer.text == _PLAN_APPROVE:
            return PlanDecision("approve")
        return PlanDecision("cancel")

    async def _prompt(
        self,
        bot: Any,
        text: str,
        pending: _PendingQuestion,
        interrupt_event: Optional[asyncio.Event],
        timeout: float,
    ) -> Tuple[Optional[_Answer], str]:
        """Post a prompt, wait for the answer, and close the prompt."""
        request_id = uuid.uuid4().hex[:12]
        reply_key = pending.reply_key

        # Register before sending, so a tap that races the send finds it.
        self._pending[request_id] = pending
        previous = self._by_reply_key.get(reply_key)
        self._by_reply_key[reply_key] = request_id
        try:
            message = await bot.send_message(
                chat_id=reply_key[0],
                text=text,
                parse_mode="HTML",
                reply_markup=self._keyboard(request_id, pending),
                message_thread_id=reply_key[1],
            )
            answer, outcome = await self._wait(pending.future, interrupt_event, timeout)
        finally:
            self._pending.pop(request_id, None)
            if self._by_reply_key.get(reply_key) == request_id:
                if previous is not None and previous in self._pending:
                    self._by_reply_key[reply_key] = previous
                else:
                    self._by_reply_key.pop(reply_key, None)

        if answer is None:
            footer = _OUTCOMES[pending.kind][outcome]
        elif pending.kind == "plan" and answer.typed:
            footer = "✏️ <b>Sent back for revision:</b> " + escape_html(
                _clip(answer.text, _MAX_QUESTION_CHARS)
            )
        else:
            footer = f"✅ <b>{escape_html(_clip(answer.text, _MAX_QUESTION_CHARS))}</b>"
        try:
            await message.edit_text(
                f"{text}\n\n{footer}", parse_mode="HTML", reply_markup=None
            )
        except Exception as exc:
            logger.debug("Could not update prompt message", error=str(exc))
        return answer, footer

    async def _wait(
        self,
        future: "asyncio.Future[Optional[_Answer]]",
        interrupt_event: Optional[asyncio.Event],
        timeout: float,
    ) -> Tuple[Optional[_Answer], str]:
        """Wait for an answer; return it with a status line for the message."""
        waiters: Set["asyncio.Future[Any]"] = {future}
        interrupt_task = None
        if interrupt_event is not None:
            interrupt_task = asyncio.ensure_future(interrupt_event.wait())
            waiters.add(interrupt_task)
        try:
            await asyncio.wait(
                waiters,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if interrupt_task is not None:
                interrupt_task.cancel()

        if future.done():
            answer = future.result()
            return answer, ("skipped" if answer is None else "")
        future.cancel()
        if interrupt_event is not None and interrupt_event.is_set():
            return None, "stopped"
        return None, "timeout"

    @staticmethod
    def _render(
        question: Dict[str, Any],
        options: List[Dict[str, Any]],
        position: Tuple[int, int],
    ) -> str:
        index, total = position
        heading = "❓ <b>Claude asks</b>"
        if total > 1:
            heading += f" ({index}/{total})"
        header = question.get("header")
        if header:
            heading += f" · <i>{escape_html(_clip(header, 60))}</i>"

        lines = [
            heading,
            escape_html(_clip(question.get("question", ""), _MAX_QUESTION_CHARS)),
        ]
        if options:
            lines.append("")
            for option in options:
                line = f"• <b>{escape_html(_clip(option['label'], 100))}</b>"
                description = option.get("description")
                if description:
                    line += " — " + escape_html(
                        _clip(description, _MAX_DESCRIPTION_CHARS)
                    )
                lines.append(line)
            lines.append("")
            if question.get("multiSelect"):
                lines.append("<i>Pick any that apply, then tap Done.</i>")
            lines.append("<i>Or send a message to answer in your own words.</i>")
        else:
            lines.append("")
            lines.append("<i>Send your answer as a message.</i>")
        return "\n".join(lines)

    @staticmethod
    def _keyboard(request_id: str, pending: _PendingQuestion) -> InlineKeyboardMarkup:
        data = f"{CALLBACK_PREFIX}{request_id}:"
        if pending.kind == "plan":
            return InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(_PLAN_APPROVE, callback_data=f"{data}o0"),
                        InlineKeyboardButton(_PLAN_CANCEL, callback_data=f"{data}skip"),
                    ],
                    [InlineKeyboardButton("✏️ Revise…", callback_data=f"{data}other")],
                ]
            )
        rows: List[List[InlineKeyboardButton]] = []
        for index, label in enumerate(pending.labels):
            text = _clip(label, _MAX_BUTTON_CHARS)
            if pending.multi_select:
                text = ("☑️ " if index in pending.selected else "◻️ ") + text
            rows.append([InlineKeyboardButton(text, callback_data=f"{data}o{index}")])

        controls = []
        if pending.labels:
            controls.append(
                InlineKeyboardButton("✏️ Other…", callback_data=f"{data}other")
            )
        if pending.multi_select:
            controls.append(InlineKeyboardButton("Done ✓", callback_data=f"{data}done"))
        if controls:
            rows.append(controls)
        rows.append(
            [InlineKeyboardButton("🤷 Let Claude decide", callback_data=f"{data}skip")]
        )
        return InlineKeyboardMarkup(rows)

    # ------------------------------------------------------------------
    # Answers
    # ------------------------------------------------------------------

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle ``askq:<request>:<action>`` button presses."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        try:
            request_id, action = query.data[len(CALLBACK_PREFIX) :].split(":", 1)
        except ValueError:
            await query.answer()
            return

        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            await query.answer("This question is closed.")
            return
        if query.from_user.id != pending.user_id:
            await query.answer(
                "Only the person Claude asked can answer.", show_alert=True
            )
            return

        if action == "skip":
            pending.future.set_result(None)
            await query.answer(
                "Plan cancelled." if pending.kind == "plan" else "Claude will decide."
            )
        elif action == "other":
            hint = (
                "Send a message describing what to change."
                if pending.kind == "plan"
                else "Send your answer as a message."
            )
            await query.answer(hint, show_alert=True)
        elif action == "done":
            if not pending.selected:
                await query.answer("Pick at least one option first.", show_alert=True)
                return
            labels = [pending.labels[i] for i in sorted(pending.selected)]
            pending.future.set_result(_Answer(", ".join(labels)))
            await query.answer()
        elif action.startswith("o") and action[1:].isdigit():
            index = int(action[1:])
            if index >= len(pending.labels):
                await query.answer()
                return
            if not pending.multi_select:
                pending.future.set_result(_Answer(pending.labels[index]))
                await query.answer()
                return
            pending.selected ^= {index}
            await query.answer()
            try:
                await query.edit_message_reply_markup(
                    reply_markup=self._keyboard(request_id, pending)
                )
            except Exception as exc:
                logger.debug("Could not refresh question keyboard", error=str(exc))
        else:
            await query.answer()

    @staticmethod
    def _reply_key(update: Update) -> Optional[_ReplyKey]:
        message = update.message
        if message is None or update.effective_user is None:
            return None
        text = message.text
        if not text or text.startswith("/"):
            return None
        return (message.chat.id, message.message_thread_id, update.effective_user.id)

    def _open_question(self, key: _ReplyKey) -> Optional[_PendingQuestion]:
        request_id = self._by_reply_key.get(key)
        pending = self._pending.get(request_id) if request_id else None
        if pending is None or pending.future.done():
            return None
        return pending

    def is_answer(self, update: object) -> bool:
        """Whether ``update`` is a typed answer to an open question."""
        if not isinstance(update, Update):
            return False
        key = self._reply_key(update)
        return key is not None and self._open_question(key) is not None

    def claim_answer(self, update: object) -> bool:
        """Reserve the open question for ``update`` as it arrives.

        True for the first message that can answer an open question and
        that nothing else has claimed yet. That message may skip the
        sequential lock; a second one sent before it was handled may not,
        since it would find the question answered and start a new run while
        the one that asked is still going.
        """
        if not isinstance(update, Update):
            return False
        key = self._reply_key(update)
        if key is None or key in self._claims or self._open_question(key) is None:
            return False
        self._claims[key] = update.update_id
        return True

    def release_answer(self, update: object) -> None:
        """Drop ``update``'s claim, whether or not it answered."""
        if not isinstance(update, Update):
            return
        key = self._reply_key(update)
        if key is not None and self._claims.get(key) == update.update_id:
            del self._claims[key]

    def holds_claim(self, update: Update) -> bool:
        """Whether ``update`` skipped the sequential lock as an answer."""
        key = self._reply_key(update)
        return key is not None and self._claims.get(key) == update.update_id

    def take_answer(self, update: Update) -> bool:
        """Resolve the open question with the typed text; False if none.

        A question another message has claimed is left to that message.
        """
        key = self._reply_key(update)
        if key is None:
            return False
        claim = self._claims.get(key)
        if claim is not None and claim != update.update_id:
            return False
        pending = self._open_question(key)
        if pending is None:
            return False
        assert update.message is not None and update.message.text is not None
        # Keep the user's line breaks; only bound the length.
        pending.future.set_result(
            _Answer(update.message.text[:_MAX_TYPED_ANSWER_CHARS], typed=True)
        )
        # Answered: the next question (if any) is open to a new claim.
        self._claims.pop(key, None)
        return True
