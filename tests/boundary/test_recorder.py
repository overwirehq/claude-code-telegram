"""Round trip: record a fake run, replay the recording, get the same result.

This checks ``tests/harness/recorder.py`` without a CLI. If a recording made
from the live CLI ever stops replaying faithfully, the cause is the CLI's
output, not the recorder.
"""

from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.claude.sdk_integration import ClaudeResponse, StreamUpdate
from tests.boundary.conftest import make_manager
from tests.harness.fake_cli import SCENARIO_DIR, FakeCLI
from tests.harness.recorder import Recording, to_scenario, write_scenario

REPLAYABLE = sorted(
    p.stem for p in SCENARIO_DIR.glob("*.jsonl") if p.stem != "long_running"
)


async def _run(fake_cli: FakeCLI, project_dir: Path) -> Dict[str, Any]:
    deltas: List[str] = []

    async def on_update(update: StreamUpdate) -> None:
        if update.type == "stream_delta" and update.content:
            deltas.append(update.content)

    response: ClaudeResponse = await make_manager(project_dir).execute_command(
        "go", project_dir, stream_callback=on_update
    )
    return {
        "content": response.content,
        "subtype": response.result_subtype,
        "num_turns": response.num_turns,
        "denials": response.permission_denials,
        "tools": [t["name"] for t in response.tools_used],
        "decisions": [(d.tool_name, d.outcome) for d in fake_cli.last.decisions],
        "deltas": deltas,
    }


@pytest.mark.parametrize("name", REPLAYABLE)
async def test_recording_replays_identically(
    fake_cli: FakeCLI,
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
) -> None:
    fake_cli.play(name)
    recording = Recording()
    recording.install(monkeypatch)
    original = await _run(fake_cli, project_dir)

    path = write_scenario(name, recording.to_scenario(), "round trip", tmp_path)
    fake_cli.steps = _load(path)
    replayed = await _run(fake_cli, project_dir)

    assert replayed == original


def _load(path: Path) -> List[Dict[str, Any]]:
    import json

    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("//")
    ]


def test_conversion_drops_control_traffic_and_folds_tool_results() -> None:
    received = [
        {"type": "control_response", "response": {"request_id": "r1"}},
        {
            "type": "system",
            "subtype": "init",
            "session_id": "s",
            "slash_commands": ["a"],
            "tools": ["Read"],
        },
        {"type": "system", "subtype": "status", "session_id": "s"},
        {
            "type": "assistant",
            "session_id": "s",
            "uuid": "u1",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                    {"type": "tool_use", "id": "t2", "name": "Write", "input": {}},
                ]
            },
        },
        {
            "type": "control_request",
            "request_id": "r2",
            "request": {"subtype": "can_use_tool"},
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": "file body"}],
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "t2",
                        "content": "denied",
                        "is_error": True,
                    },
                ]
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Hi"},
            },
        },
        {"type": "stream_event", "event": {"type": "message_start"}},
        {
            "type": "result",
            "subtype": "success",
            "session_id": "s",
            "permission_denials": [{"tool_name": "Write"}],
        },
    ]

    scenario = to_scenario(received)

    assert scenario == [
        {"type": "system", "subtype": "init", "tools": ["Read"]},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Read",
                        "input": {},
                        "_result": "file body",
                    },
                    {"type": "tool_use", "id": "t2", "name": "Write", "input": {}},
                ]
            },
        },
        {"fake": "stream_text", "text": "Hi"},
        {"type": "result", "subtype": "success"},
    ]
