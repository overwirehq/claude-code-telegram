"""A fake Claude Code CLI that a real ``ClaudeSDKClient`` can drive.

Why this exists (#234): before this harness every test that touched the SDK
patched ``ClaudeSDKClient`` out entirely, so nothing exercised the control
protocol, the ``can_use_tool`` round trip, or the argv the SDK actually builds
from our ``ClaudeAgentOptions``. Three security bugs in a row (#219, #221,
#244) lived exactly there.

How it works: ``ClaudeSDKClient`` constructs ``SubprocessCLITransport`` at
connect time. :class:`FakeCLITransport` subclasses it and replaces only the
process I/O. So in a test:

* our ``ClaudeSDKManager`` code runs unchanged,
* the real SDK client and ``Query`` run unchanged (initialize handshake,
  control requests, message parsing, disconnect),
* the real ``_build_command`` produces the argv, so assertions about
  ``--allowedTools`` or ``--settings`` check what the CLI would really receive,
* the CLI's side is played from a *scenario*: a list of wire-format messages
  (the same JSON lines ``claude --output-format stream-json`` prints).

The one piece of CLI behaviour the fake has to *emulate* rather than replay is
permission resolution: for each ``tool_use`` it decides, in the CLI's order,
whether a ``PreToolUse`` hook blocks or allows it, a deny rule blocks it, an
allow rule pre-approves it, it is a read inside the working directory (allowed
without asking), sandboxed Bash is auto-allowed, or the SDK is asked via a
``can_use_tool`` control request. That
emulation is deliberately simple (see :func:`rule_matches`) and is what the
opt-in live suite in ``tests/live`` exists to keep honest.

Scenario format (JSONL, one object per line):

* A line with a ``type`` of ``system``, ``assistant``, ``user``,
  ``stream_event`` or ``result`` is emitted to the SDK as-is, after defaults are
  filled in (``session_id``, ``uuid``, the numeric fields ``result`` needs).
* In an ``assistant`` line, every ``tool_use`` block goes through permission
  resolution after the message is emitted, and the fake then emits the
  ``tool_result`` the CLI would: the block's ``_result`` text when the call was
  allowed, an error carrying the denial message when it was not. ``_result`` is
  stripped before the message is sent.
* A ``result`` line without ``permission_denials`` gets the denials the fake
  actually made during this run, in the CLI's shape.
* ``{"fake": "stream_text", "text": "..."}`` emits a ``text_delta``
  ``stream_event``, but only when the argv has ``--include-partial-messages``
  (as the real CLI only streams partials when asked).
* ``{"fake": "pause"}`` blocks until the transport is closed -- a run that is
  still working when the user presses Stop.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import itertools
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Sequence

from claude_agent_sdk import CLIConnectionError
from claude_agent_sdk._internal.transport import subprocess_cli
from claude_agent_sdk._internal.transport.subprocess_cli import (
    SubprocessCLITransport,
)

SCENARIO_DIR = Path(__file__).parent / "scenarios"
DEFAULT_SESSION_ID = "fake-session-0001"

_EMITTED_TYPES = {"system", "assistant", "user", "stream_event", "result"}
_FILE_PATH_KEYS = ("file_path", "path", "notebook_path")
_BASH_SPLIT_TOKENS = {"&&", "||", ";", "|"}
# Tools the CLI runs without asking when they stay inside the working
# directory (checked live by tests/live/test_cli_contract.py).
READ_ONLY_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})
# Tools the CLI runs without any permission check: EnterPlanMode never
# produces a can_use_tool request (seen against the real CLI).
NO_PERMISSION_TOOLS = frozenset({"EnterPlanMode"})

_EOF = object()


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


def load_scenario(name: str) -> List[Dict[str, Any]]:
    """Load ``tests/harness/scenarios/<name>.jsonl``."""
    path = SCENARIO_DIR / f"{name}.jsonl"
    steps: List[Dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        try:
            steps.append(json.loads(line))
        except json.JSONDecodeError as exc:  # pragma: no cover - fixture bug
            raise ValueError(f"{path}:{lineno}: {exc}") from exc
    return steps


# --------------------------------------------------------------------------
# Permission-rule emulation
# --------------------------------------------------------------------------


def split_rules(value: str) -> List[str]:
    """Split an ``--allowedTools`` value on commas outside parentheses."""
    rules: List[str] = []
    depth = 0
    current = ""
    for ch in value:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            if current.strip():
                rules.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        rules.append(current.strip())
    return rules


def _bash_subcommands(command: str) -> List[str]:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return [command]
    parts: List[List[str]] = [[]]
    for token in tokens:
        if token in _BASH_SPLIT_TOKENS:
            parts.append([])
        else:
            parts[-1].append(token)
    return [" ".join(p) for p in parts if p]


def rule_matches(rule: str, tool_name: str, tool_input: Dict[str, Any]) -> bool:
    """Approximate the CLI's matching of one permission rule against a call.

    * ``Tool`` matches every call to ``Tool``.
    * ``Bash(prefix:*)`` matches when *every* subcommand starts with
      ``prefix``; ``Bash(exact)`` matches that exact command.
    * ``Read(glob)`` / ``Write(glob)`` / ``Edit(glob)``: the glob is matched
      against the call's path; a leading ``//`` means the filesystem root.

    This is an approximation on purpose. Where it matters, the live suite
    checks the real CLI agrees.
    """
    if "(" not in rule:
        return rule == tool_name
    name, _, rest = rule.partition("(")
    if name != tool_name or not rest.endswith(")"):
        return False
    spec = rest[:-1]

    if tool_name == "Bash":
        command = str(tool_input.get("command", ""))
        subcommands = _bash_subcommands(command) or [command]
        if spec.endswith(":*"):
            prefix = spec[:-2]
            return all(
                sub == prefix or sub.startswith(prefix + " ") for sub in subcommands
            )
        return command == spec

    path = next(
        (str(tool_input[k]) for k in _FILE_PATH_KEYS if tool_input.get(k)), None
    )
    if path is None:
        return False
    pattern = "/" + spec[2:] if spec.startswith("//") else spec
    return fnmatch.fnmatch(path, pattern) or pattern in ("*", "**")


# --------------------------------------------------------------------------
# The transport
# --------------------------------------------------------------------------


@dataclass
class Decision:
    """How one ``tool_use`` was resolved during a run."""

    tool_name: str
    tool_input: Dict[str, Any]
    tool_use_id: str
    # pre_approved: an --allowedTools rule matched, the SDK was never asked.
    # denied_by_rule: a --disallowedTools rule matched.
    # read_in_cwd: a read-only tool inside the working directory, which the
    #   CLI allows without asking.
    # sandbox_auto: sandboxed Bash auto-approved by --settings.
    # denied_by_hook: a PreToolUse hook returned permissionDecision "deny".
    # allowed / denied: the SDK's can_use_tool answered.
    # no_prompt: nothing allowed it and there was no permission prompt tool.
    # no_permission_needed: a tool the CLI runs without asking (EnterPlanMode).
    outcome: str
    message: Optional[str] = None
    # The input the SDK's can_use_tool substituted (``updatedInput``), which
    # the CLI runs the tool with -- e.g. AskUserQuestion's answers.
    updated_input: Optional[Dict[str, Any]] = None
    # ``updatedPermissions`` on an allow (e.g. a setMode after plan approval)
    # and ``interrupt`` on a deny, as the SDK sent them.
    updated_permissions: Optional[List[Dict[str, Any]]] = None
    interrupt: bool = False

    @property
    def asked_sdk(self) -> bool:
        return self.outcome in ("allowed", "denied")

    @property
    def denied(self) -> bool:
        return not self.permitted

    @property
    def permitted(self) -> bool:
        return self.outcome in (
            "pre_approved",
            "read_in_cwd",
            "sandbox_auto",
            "allowed",
            "no_permission_needed",
        )


@dataclass
class FakeCLIState:
    """What one fake CLI process saw and did, for assertions."""

    argv: List[str] = field(default_factory=list)
    prompts: List[Any] = field(default_factory=list)
    control_requests_received: List[Dict[str, Any]] = field(default_factory=list)
    decisions: List[Decision] = field(default_factory=list)
    emitted: List[Dict[str, Any]] = field(default_factory=list)
    connected: bool = False
    closed: bool = False
    input_ended: bool = False
    # The CLI's current permission mode, as PreToolUse hooks see it: the
    # --permission-mode flag, "plan" after EnterPlanMode, and the mode an
    # approved ExitPlanMode switches to ("default" unless a setMode says
    # otherwise; checked live by tests/live/test_live_bot.py).
    permission_mode: str = "default"

    # -- argv helpers ------------------------------------------------------

    def flag(self, name: str) -> Optional[str]:
        """Value of ``name`` in argv (``--x v`` or ``--x=v``), or None."""
        for arg in self.argv:
            if arg.startswith(name + "="):
                return arg[len(name) + 1 :]
        if name in self.argv:
            idx = self.argv.index(name)
            if idx + 1 < len(self.argv):
                return self.argv[idx + 1]
        return None

    def has_flag(self, name: str) -> bool:
        return name in self.argv or any(a.startswith(name + "=") for a in self.argv)

    @property
    def allowed_rules(self) -> List[str]:
        value = self.flag("--allowedTools")
        return split_rules(value) if value else []

    @property
    def disallowed_rules(self) -> List[str]:
        value = self.flag("--disallowedTools")
        return split_rules(value) if value else []

    @property
    def settings(self) -> Dict[str, Any]:
        value = self.flag("--settings")
        if not value:
            return {}
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def decision_for(self, tool_name: str) -> Decision:
        matches = [d for d in self.decisions if d.tool_name == tool_name]
        assert matches, f"no {tool_name} call in {self.decisions!r}"
        assert len(matches) == 1, f"several {tool_name} calls: {matches!r}"
        return matches[0]


class FakeCLITransport(SubprocessCLITransport):
    """Stands in for the CLI subprocess; see the module docstring."""

    # Set by FakeCLI.install(); one transport is created per connect attempt.
    controller: "FakeCLI"

    def __init__(self, prompt: Any, options: Any) -> None:
        super().__init__(prompt=prompt, options=options)
        self._cli_path = "claude"
        self.state = FakeCLIState()
        self._outbox: "asyncio.Queue[Any]" = asyncio.Queue()
        self._pending: Dict[str, "asyncio.Future[Dict[str, Any]]"] = {}
        self._closed_event = asyncio.Event()
        self._runner: Optional["asyncio.Task[None]"] = None
        self._ready = False
        self._ids = itertools.count(1)
        self._hooks: Dict[str, Any] = {}
        self._steps = copy.deepcopy(self.controller.steps)
        self._connect_error = self.controller.take_connect_error()
        self.controller.transports.append(self)

    # -- Transport API -----------------------------------------------------

    async def connect(self) -> None:
        if self._connect_error is not None:
            raise CLIConnectionError(self._connect_error)
        self.state.argv = self._build_command()
        self.state.permission_mode = self.state.flag("--permission-mode") or "default"
        self.state.connected = True
        self._ready = True

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            if line.strip():
                await self._handle_inbound(json.loads(line))

    def read_messages(self) -> AsyncIterator[Dict[str, Any]]:
        return self._read()

    async def _read(self) -> AsyncIterator[Dict[str, Any]]:
        while True:
            item = await self._outbox.get()
            if item is _EOF:
                return
            yield item

    async def close(self) -> None:
        if self.state.closed:
            return
        self.state.closed = True
        self._ready = False
        self._closed_event.set()
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        if self._runner is not None and not self._runner.done():
            self._runner.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._runner), timeout=1)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._outbox.put_nowait(_EOF)

    def is_ready(self) -> bool:
        return self._ready

    async def end_input(self) -> None:
        self.state.input_ended = True

    # -- Inbound (SDK -> CLI) ---------------------------------------------

    async def _handle_inbound(self, msg: Dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "control_request":
            request = msg.get("request", {})
            self.state.control_requests_received.append(request)
            # initialize, interrupt and anything else: acknowledge.
            response: Dict[str, Any] = {}
            if request.get("subtype") == "initialize":
                self._hooks = request.get("hooks") or {}
                response = {"commands": [], "output_style": "default"}
            await self._send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": msg.get("request_id"),
                        "response": response,
                    },
                }
            )
        elif kind == "control_response":
            payload = msg.get("response", {})
            fut = self._pending.pop(str(payload.get("request_id")), None)
            if fut is not None and not fut.done():
                fut.set_result(payload)
        elif kind == "user":
            self.state.prompts.append(msg.get("message", {}).get("content"))
            if self._runner is None:
                self._runner = asyncio.create_task(self._run_script())

    # -- Outbound (CLI -> SDK) --------------------------------------------

    async def _send(self, msg: Dict[str, Any]) -> None:
        if not self.state.closed:
            if msg.get("type") != "control_response":
                self.state.emitted.append(msg)
            await self._outbox.put(msg)

    def _session_id(self) -> str:
        return self.state.flag("--resume") or self.controller.session_id

    def _with_defaults(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        msg.setdefault("session_id", self._session_id())
        msg.setdefault("uuid", f"fake-uuid-{next(self._ids)}")
        if msg["type"] in ("assistant", "user", "stream_event"):
            msg.setdefault("parent_tool_use_id", None)
        if msg["type"] == "result":
            msg.setdefault("subtype", "success")
            msg.setdefault("is_error", msg["subtype"] != "success")
            msg.setdefault("duration_ms", 1200)
            msg.setdefault("duration_api_ms", 1000)
            msg.setdefault("num_turns", 1)
            msg.setdefault("total_cost_usd", 0.01)
            if "permission_denials" not in msg:
                msg["permission_denials"] = [
                    {
                        "tool_name": d.tool_name,
                        "tool_use_id": d.tool_use_id,
                        "tool_input": d.tool_input,
                    }
                    for d in self.state.decisions
                    if not d.permitted
                ]
        return msg

    async def _run_script(self) -> None:
        try:
            for step in self._steps:
                directive = step.get("fake")
                if directive == "pause":
                    await self._closed_event.wait()
                    return
                if directive == "stream_text":
                    if self.state.has_flag("--include-partial-messages"):
                        await self._send(
                            self._with_defaults(
                                {
                                    "type": "stream_event",
                                    "event": {
                                        "type": "content_block_delta",
                                        "index": 0,
                                        "delta": {
                                            "type": "text_delta",
                                            "text": step["text"],
                                        },
                                    },
                                }
                            )
                        )
                    continue
                if directive is not None:
                    raise ValueError(f"unknown fake directive {directive!r}")
                if step.get("type") not in _EMITTED_TYPES:
                    raise ValueError(f"unknown scenario step {step!r}")

                if step["type"] == "assistant":
                    await self._emit_assistant(step)
                else:
                    await self._send(self._with_defaults(step))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - surfaced to the test
            self.controller.errors.append(exc)
            raise

    async def _emit_assistant(self, step: Dict[str, Any]) -> None:
        content = step.get("message", {}).get("content", [])
        results: Dict[str, Any] = {}
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                results[block["id"]] = block.pop("_result", "ok")
        step["message"].setdefault("model", "claude-fake")
        step["message"].setdefault("role", "assistant")
        await self._send(self._with_defaults(step))

        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_use"):
                continue
            decision = await self._resolve_permission(
                block["name"], block.get("input", {}), block["id"]
            )
            self.state.decisions.append(decision)
            self._track_mode(decision)
            if decision.permitted:
                tool_result: Dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": block["id"],
                    "content": results[block["id"]],
                }
            else:
                tool_result = {
                    "type": "tool_result",
                    "tool_use_id": block["id"],
                    "content": decision.message or "Permission denied",
                    "is_error": True,
                }
            await self._send(
                self._with_defaults(
                    {
                        "type": "user",
                        "message": {"role": "user", "content": [tool_result]},
                    }
                )
            )

    def _track_mode(self, decision: Decision) -> None:
        """Follow the permission mode changes the real CLI makes."""
        if not decision.permitted:
            return
        for update in decision.updated_permissions or []:
            if update.get("type") == "setMode" and update.get("mode"):
                self.state.permission_mode = update["mode"]
                return
        if decision.tool_name == "EnterPlanMode":
            self.state.permission_mode = "plan"
        elif decision.tool_name == "ExitPlanMode":
            self.state.permission_mode = "default"

    async def _resolve_permission(
        self, tool_name: str, tool_input: Dict[str, Any], tool_use_id: str
    ) -> Decision:
        def decision(outcome: str, message: Optional[str] = None) -> Decision:
            return Decision(tool_name, tool_input, tool_use_id, outcome, message)

        if self.state.flag("--permission-mode") == "bypassPermissions":
            return decision("pre_approved")

        # PreToolUse hooks run before any permission rule. "deny" blocks the
        # call, "allow" skips the permission check, anything else falls
        # through to the normal resolution below.
        for matcher in self._hooks.get("PreToolUse") or []:
            pattern = matcher.get("matcher")
            if pattern not in (None, "", "*") and not re.fullmatch(pattern, tool_name):
                continue
            for callback_id in matcher.get("hookCallbackIds", []):
                output = await self._ask_sdk(
                    {
                        "subtype": "hook_callback",
                        "callback_id": callback_id,
                        "input": {
                            "hook_event_name": "PreToolUse",
                            "session_id": self._session_id(),
                            "transcript_path": "/fake/transcript.jsonl",
                            "cwd": self.state.flag("--cwd") or "/fake",
                            "permission_mode": self.state.permission_mode,
                            "tool_name": tool_name,
                            "tool_input": tool_input,
                            "tool_use_id": tool_use_id,
                        },
                        "tool_use_id": tool_use_id,
                    }
                )
                specific = (output.get("response") or {}).get(
                    "hookSpecificOutput"
                ) or {}
                verdict = specific.get("permissionDecision")
                if verdict == "deny":
                    return decision(
                        "denied_by_hook", specific.get("permissionDecisionReason")
                    )
                if verdict == "allow":
                    return decision("pre_approved")

        if tool_name in NO_PERMISSION_TOOLS:
            return decision("no_permission_needed")
        if any(
            rule_matches(r, tool_name, tool_input) for r in self.state.disallowed_rules
        ):
            return decision("denied_by_rule", f"{tool_name} is disallowed")
        if any(
            rule_matches(r, tool_name, tool_input) for r in self.state.allowed_rules
        ):
            return decision("pre_approved")
        if tool_name in READ_ONLY_TOOLS and self._inside_cwd(tool_input):
            return decision("read_in_cwd")
        sandbox = self.state.settings.get("sandbox") or {}
        if (
            tool_name == "Bash"
            and sandbox.get("enabled")
            and sandbox.get("autoAllowBashIfSandboxed", True)
        ):
            return decision("sandbox_auto")
        if self.state.flag("--permission-prompt-tool") != "stdio":
            return decision(
                "no_prompt", f"Claude requested permission to use {tool_name}"
            )

        payload = await self._ask_sdk(
            {
                "subtype": "can_use_tool",
                "tool_name": tool_name,
                "input": tool_input,
                "permission_suggestions": None,
                "tool_use_id": tool_use_id,
            }
        )
        if payload.get("subtype") != "success":
            return decision(
                "denied", f"permission callback failed: {payload.get('error')}"
            )
        answer = payload.get("response", {})
        if answer.get("behavior") == "allow":
            allowed = decision("allowed")
            allowed.updated_input = answer.get("updatedInput")
            allowed.updated_permissions = answer.get("updatedPermissions")
            return allowed
        denied = decision("denied", answer.get("message"))
        denied.interrupt = bool(answer.get("interrupt"))
        return denied

    def _inside_cwd(self, tool_input: Dict[str, Any]) -> bool:
        path = next(
            (str(tool_input[k]) for k in _FILE_PATH_KEYS if tool_input.get(k)), None
        )
        if path is None or self._cwd is None:
            return True
        cwd = Path(self._cwd).resolve()
        target = (cwd / path).resolve()
        return target == cwd or cwd in target.parents

    async def _ask_sdk(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Send a control request to the SDK and wait for its response."""
        request_id = f"fake_req_{next(self._ids)}"
        fut: "asyncio.Future[Dict[str, Any]]" = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = fut
        await self._send(
            {"type": "control_request", "request_id": request_id, "request": request}
        )
        return await fut


# --------------------------------------------------------------------------
# Controller / pytest entry point
# --------------------------------------------------------------------------


class FakeCLI:
    """Installs :class:`FakeCLITransport` and collects what each run did.

    Use through the ``fake_cli`` fixture::

        fake_cli.play("write_inside")          # or fake_cli.script([...])
        response = await manager.execute_command(...)
        assert fake_cli.last.decision_for("Write").outcome == "allowed"
    """

    def __init__(self) -> None:
        self.steps: List[Dict[str, Any]] = []
        self.session_id = DEFAULT_SESSION_ID
        self.transports: List[FakeCLITransport] = []
        self.errors: List[BaseException] = []
        self._connect_errors: List[Optional[str]] = []

    def install(self, monkeypatch: Any) -> None:
        controller = self

        class _Bound(FakeCLITransport):
            pass

        _Bound.controller = controller
        monkeypatch.setattr(subprocess_cli, "SubprocessCLITransport", _Bound)

    # -- configuring a run -------------------------------------------------

    def play(self, name: str) -> "FakeCLI":
        self.steps = load_scenario(name)
        return self

    def script(self, steps: Iterable[Dict[str, Any]]) -> "FakeCLI":
        self.steps = [dict(s) for s in steps]
        return self

    def fail_connect(self, *messages: Optional[str]) -> "FakeCLI":
        """Make the next len(messages) connects raise CLIConnectionError."""
        self._connect_errors.extend(messages)
        return self

    def take_connect_error(self) -> Optional[str]:
        return self._connect_errors.pop(0) if self._connect_errors else None

    # -- inspecting runs -----------------------------------------------------

    @property
    def last(self) -> FakeCLIState:
        assert self.transports, "the fake CLI was never started"
        return self.transports[-1].state

    def assert_clean(self) -> None:
        """No scenario errors, and every connected transport was closed."""
        assert not self.errors, self.errors
        unclosed = [
            t for t in self.transports if t.state.connected and not t.state.closed
        ]
        assert not unclosed, f"{len(unclosed)} transport(s) never closed"


def tool_use(
    name: str,
    tool_input: Dict[str, Any],
    *,
    tool_id: str = "toolu_01",
    result: str = "ok",
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an ``assistant`` step that calls one tool (for inline scripts)."""
    content: List[Dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    content.append(
        {
            "type": "tool_use",
            "id": tool_id,
            "name": name,
            "input": tool_input,
            "_result": result,
        }
    )
    return {"type": "assistant", "message": {"content": content}}


def text(message: str) -> Dict[str, Any]:
    """Build an ``assistant`` step with one text block."""
    return {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": message}]},
    }


def result(**fields: Any) -> Dict[str, Any]:
    """Build a ``result`` step; unspecified fields get defaults."""
    return {"type": "result", **fields}


INIT: Dict[str, Any] = {
    "type": "system",
    "subtype": "init",
    "cwd": "/fake",
    "tools": ["Bash", "Read", "Write", "Edit"],
    "model": "claude-fake",
    "permissionMode": "default",
}


def scripted(*steps: Dict[str, Any]) -> Sequence[Dict[str, Any]]:
    """A run: the init message, then ``steps``."""
    return [dict(INIT), *steps]
