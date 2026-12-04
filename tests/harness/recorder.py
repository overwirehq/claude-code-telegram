"""Record what the real Claude Code CLI emits, as a replay scenario.

The scenarios in ``tests/harness/scenarios`` start hand-written in the CLI's
wire format. This module refreshes them from a live run, so the replay suite
tracks what the CLI actually sends rather than what we think it sends.

Usage (needs Claude Code credentials, costs a few cents)::

    poetry run python -m tests.harness.recorder text_only \\
        "What is 2 + 2? Reply with just the number."

The run goes through the real ``ClaudeSDKManager`` with a ``SecurityValidator``
against a throwaway project directory, so the recording contains exactly the
messages the bot would see. Recording works by wrapping whatever transport
class the SDK is about to use, which is also how the round-trip test in
``tests/boundary/test_recorder.py`` checks this module without a CLI.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Type

from claude_agent_sdk._internal.transport import subprocess_cli

SCENARIO_DIR = Path(__file__).parent / "scenarios"

# Fields of the init message worth keeping; the rest (slash commands, MCP
# status, plugin lists, ...) is environment noise.
_INIT_KEEP = ("type", "subtype", "cwd", "tools", "model", "permissionMode")
# Per-run identifiers the fake fills in itself.
_VOLATILE = ("session_id", "uuid")


class Recording:
    """Raw wire traffic captured from one or more transports."""

    def __init__(self) -> None:
        self.received: List[Dict[str, Any]] = []  # CLI -> SDK
        self.sent: List[Dict[str, Any]] = []  # SDK -> CLI

    def wrap(self, base: Type[Any]) -> Type[Any]:
        """Subclass ``base`` so every message in either direction is kept."""
        recording = self

        class RecordingTransport(base):  # type: ignore[misc, valid-type]
            def read_messages(self) -> AsyncIterator[Dict[str, Any]]:
                inner = super().read_messages()

                async def tee() -> AsyncIterator[Dict[str, Any]]:
                    async for msg in inner:
                        recording.received.append(json.loads(json.dumps(msg)))
                        yield msg

                return tee()

            async def write(self, data: str) -> None:
                for line in data.splitlines():
                    if line.strip():
                        recording.sent.append(json.loads(line))
                await super().write(data)

        return RecordingTransport

    def install(self, monkeypatch: Optional[Any] = None) -> None:
        """Wrap the transport class the SDK will construct next."""
        wrapped = self.wrap(subprocess_cli.SubprocessCLITransport)
        if monkeypatch is not None:
            monkeypatch.setattr(subprocess_cli, "SubprocessCLITransport", wrapped)
        else:
            subprocess_cli.SubprocessCLITransport = wrapped  # type: ignore[misc]

    def to_scenario(self) -> List[Dict[str, Any]]:
        return to_scenario(self.received)


def _tool_results(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    for msg in messages:
        if msg.get("type") != "user":
            continue
        content = msg.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results[block.get("tool_use_id", "")] = block
    return results


def _result_text(block: Dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return "" if content is None else str(content)


def to_scenario(received: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Turn captured CLI output into the scenario format ``fake_cli`` plays.

    * control traffic is dropped -- the fake regenerates permission requests
      from its own rule emulation, so a replay can make a *different* decision
      from the recording (that is the point of a regression test);
    * ``tool_result`` messages are folded back onto their ``tool_use`` as
      ``_result``, because the fake emits them after resolving permission;
    * text deltas become ``{"fake": "stream_text"}`` and other stream events
      are dropped;
    * a result's ``permission_denials`` is dropped so the fake reports the
      denials it actually made;
    * session ids and uuids are dropped so the fake fills its own.
    """
    results = _tool_results(received)
    scenario: List[Dict[str, Any]] = []
    for raw in received:
        msg = json.loads(json.dumps(raw))
        kind = msg.get("type")
        if kind in ("control_request", "control_response", "control_cancel_request"):
            continue
        if kind == "stream_event":
            event = msg.get("event") or {}
            delta = event.get("delta") or {}
            if (
                event.get("type") == "content_block_delta"
                and delta.get("type") == "text_delta"
            ):
                scenario.append({"fake": "stream_text", "text": delta.get("text", "")})
            continue
        if kind == "user":
            content = msg.get("message", {}).get("content")
            if isinstance(content, list) and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue  # regenerated by the fake
        if kind == "system":
            if msg.get("subtype") != "init":
                continue
            msg = {k: msg[k] for k in _INIT_KEEP if k in msg}
        for key in _VOLATILE:
            msg.pop(key, None)
        if kind == "assistant":
            for block in msg.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    recorded = results.get(block.get("id", ""))
                    if recorded is not None and not recorded.get("is_error"):
                        block["_result"] = _result_text(recorded)
        if kind == "result":
            msg.pop("permission_denials", None)
        scenario.append(msg)
    return scenario


def write_scenario(
    name: str, scenario: List[Dict[str, Any]], comment: str, directory: Path
) -> Path:
    path = directory / f"{name}.jsonl"
    lines = [f"// {line}" for line in comment.splitlines()]
    lines += [json.dumps(step, ensure_ascii=False) for step in scenario]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _seed_project(root: Path) -> None:
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "main.py").write_text("print('hi')\n", encoding="utf-8")


async def _record(name: str, prompt: str, max_turns: int, model: str) -> Path:
    from src.claude.sdk_integration import ClaudeSDKManager
    from src.config.settings import Settings
    from src.security.validators import SecurityValidator

    recording = Recording()
    recording.install()
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        _seed_project(project)
        settings = Settings(
            telegram_bot_token="record:token",
            telegram_bot_username="recorder",
            approved_directory=project,
            claude_max_turns=max_turns,
            claude_model=model,
            enable_mcp=False,
        )
        manager = ClaudeSDKManager(settings, SecurityValidator(project))

        async def on_update(_: Any) -> None:
            return None

        await manager.execute_command(prompt, project, stream_callback=on_update)

    comment = (
        f"Recorded from a live run: {prompt!r} (max_turns={max_turns}).\n"
        "Refresh: poetry run python -m tests.harness.recorder "
        f"{name} {json.dumps(prompt)} --max-turns {max_turns}"
    )
    return write_scenario(name, recording.to_scenario(), comment, SCENARIO_DIR)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("name", help="scenario file name, without .jsonl")
    parser.add_argument("prompt", help="what to ask Claude")
    parser.add_argument("--max-turns", type=int, default=10)
    parser.add_argument(
        "--model",
        default=os.environ.get("CLAUDE_LIVE_MODEL", "haiku"),
        help="model for the recording run (default: haiku)",
    )
    args = parser.parse_args(argv)
    path = asyncio.run(_record(args.name, args.prompt, args.max_turns, args.model))
    print(f"wrote {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
