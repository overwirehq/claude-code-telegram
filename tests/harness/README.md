# SDK-boundary test harness

Tests for the seam between the bot and the Claude Code CLI (#234). Two layers:

| Layer | Where | Runs | Needs |
|---|---|---|---|
| Replay | `tests/boundary/` | every `make test`, every PR | nothing |
| Live | `tests/live/` | `make test-live`, nightly CI, SDK bumps | Claude credentials, a few cents |

## Replay: the fake CLI

`fake_cli.py` replaces the CLI **subprocess** and nothing else. The SDK builds
`SubprocessCLITransport` when it connects; the `fake_cli` fixture swaps in a
subclass that keeps `_build_command()` and replaces the process I/O. So in a
replay test the bot's `ClaudeSDKManager`, the SDK's `ClaudeSDKClient` and
`Query` (initialize handshake, control protocol, message parsing) all run
unchanged.

The CLI's side comes from a scenario: JSONL in the CLI's own
`--output-format stream-json` wire format, in `scenarios/`, or built inline
with the `scripted()`, `tool_use()`, `text()` and `result()` helpers.

```python
async def test_write_outside_is_denied(fake_cli, project_dir):
    fake_cli.script(scripted(
        tool_use("Write", {"file_path": "/etc/hosts", "content": "x"}),
        result(),
    ))

    response = await make_manager(project_dir).execute_command("go", project_dir)

    decision = fake_cli.last.decision_for("Write")
    assert decision.asked_sdk and decision.denied
    assert response.permission_denials[0]["tool_name"] == "Write"
```

What a test can inspect on `fake_cli.last`:

- `argv`, `flag("--max-turns")`, `allowed_rules`, `disallowed_rules`,
  `settings` (the parsed `--settings` JSON): what the CLI would have been told.
- `decisions`: how each `tool_use` was resolved. `outcome` is one of
  `pre_approved`, `read_in_cwd`, `sandbox_auto`, `denied_by_rule`,
  `denied_by_hook`, `no_prompt`, or, when the SDK's `can_use_tool` was asked,
  `allowed` / `denied`.
- `prompts`, `control_requests_received`, `emitted`, `closed`.

`fake_cli.fail_connect("...")` makes the next connect raise
`CLIConnectionError`, for the retry path. `{"fake": "pause"}` in a scenario
holds the run open until the transport is closed, for stop and timeout.

### What the fake emulates

Messages are replayed. **Permission resolution is emulated**, in the CLI's
order: PreToolUse hooks, `--disallowedTools`, `--allowedTools` (whole-tool
and scoped rules such as `Bash(git:*)` / `Write(*)`), read-only tools inside
the working directory, sandboxed Bash with `autoAllowBashIfSandboxed`, then a
`can_use_tool` control request to the SDK. After each call the fake emits the
`tool_result` the CLI would, and a `result` without `permission_denials` gets
the denials the fake actually made.

That emulation is an approximation, and it is the part that can drift when
the CLI changes. Every assumption it makes has a matching test in
`tests/live/test_cli_contract.py` that runs against the real CLI. If one
fails after an SDK bump, fix the fake first.

### Pinning open bugs

A boundary test for a bug that is open on `main` is marked
`@pytest.mark.xfail(strict=True, reason="#NNN: ...")`. When the fix lands the
test passes, strict xfail fails the suite, and the fix PR deletes the marker.

## Live: the real CLI

`tests/live/` is skipped unless `CLAUDE_LIVE_TESTS=1`. It uses
`ANTHROPIC_API_KEY` or an existing Claude Code login, and the `haiku` model
unless `CLAUDE_LIVE_MODEL` says otherwise.

- `test_cli_contract.py`: the plain SDK against the real CLI, one test per
  assumption in the fake.
- `test_live_bot.py`: the bot's `ClaudeSDKManager` end to end: resume, writes
  and Bash escapes blocked (asserted on the filesystem), interactive approval
  both ways, stop and streaming.

The model has to cooperate for a permission test to mean anything. When it
does not call the tool a test needs, the test fails as "inconclusive" rather
than passing; re-run it.

## Recording scenarios

```bash
poetry run python -m tests.harness.recorder text_only \
    "What is 2 + 2? Reply with just the number."
```

runs the bot's manager against the real CLI and writes
`scenarios/text_only.jsonl`. The recorder drops control traffic, folds
`tool_result` messages back onto their `tool_use` as `_result`, turns text
deltas into `{"fake": "stream_text"}` steps and drops ids, so a replay makes
its own permission decisions. `tests/boundary/test_recorder.py` checks that a
recorded fake run replays to the same result.
