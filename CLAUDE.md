# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Telegram bot providing remote access to Claude Code. Python 3.10+, built with Poetry, using `python-telegram-bot` for Telegram and `claude-agent-sdk` for Claude Code integration.

## Commands

```bash
make dev              # Install all deps (including dev)
make install          # Production deps only
make run              # Run the bot
make run-debug        # Run with debug logging
make test             # Run tests with coverage
make lint             # Black + isort + flake8 + mypy
make format           # Auto-format with black + isort

# Run a single test
poetry run pytest tests/unit/test_config.py -k test_name -v

# Type checking only
poetry run mypy src

make test-boundary    # SDK-boundary replay tests (fake CLI, no credentials)
make test-live        # Real Claude Code CLI; needs credentials, costs tokens
```

### Testing the SDK boundary

Changes to `src/claude/sdk_integration.py` need a test in `tests/boundary/`, not only a mocked unit test. Those tests run the real `ClaudeSDKClient` over `tests/harness/fake_cli.py`, which stands in for the CLI subprocess: assert on `fake_cli.last.argv` / `allowed_rules` / `settings` for what the CLI receives, and on `fake_cli.last.decisions` for whether each tool call was pre-approved, asked through `can_use_tool`, or denied. A test marked `xfail(strict=True)` pins an open bug; delete the marker in the PR that fixes it. The fake's permission emulation is checked against the real CLI by `tests/live/test_cli_contract.py` (nightly, `.github/workflows/live-cli.yml`).

## Architecture

### Claude SDK Integration

`ClaudeIntegration` (facade in `src/claude/facade.py`) wraps `ClaudeSDKManager` (`src/claude/sdk_integration.py`), which uses `claude-agent-sdk` with `ClaudeSDKClient` for async streaming. Session IDs come from Claude's `ResultMessage`, not generated locally.

Sessions auto-resume: per user+directory, persisted in SQLite.

### Request Flow

**Agentic mode** (default, `AGENTIC_MODE=true`):

```
Telegram message -> Security middleware (group -3) -> Auth middleware (group -2)
-> Rate limit (group -1) -> MessageOrchestrator.agentic_text() (group 10)
-> ClaudeIntegration.run_command() -> SDK
-> Response parsed -> Stored in SQLite -> Sent back to Telegram
```

**External triggers** (webhooks, scheduler):

```
Webhook POST /webhooks/{provider} -> Signature verification -> Deduplication
-> Publish WebhookEvent to EventBus -> AgentHandler.handle_webhook()
-> ClaudeIntegration.run_command() -> Publish AgentResponseEvent
-> NotificationService -> Rate-limited Telegram delivery
```

**Classic mode** (`AGENTIC_MODE=false`): Same middleware chain, but routes through full command/message handlers in `src/bot/handlers/` with 15 commands and inline keyboards.

### Dependency Injection

Bot handlers access dependencies via `context.bot_data`:
```python
context.bot_data["auth_manager"]
context.bot_data["claude_integration"]
context.bot_data["storage"]
context.bot_data["security_validator"]
```

### Key Directories

- `src/config/` -- Pydantic Settings v2 config with env detection, feature flags (`features.py`), YAML project loader (`loader.py`)
- `src/bot/handlers/` -- Telegram command, message, and callback handlers (classic mode + project thread commands)
- `src/bot/middleware/` -- Auth, rate limit, security input validation
- `src/bot/features/` -- Git integration, file handling, quick actions, session export
- `src/bot/orchestrator.py` -- MessageOrchestrator: routes to agentic or classic handlers, project-topic routing
- `src/bot/commands.py` -- commands both modes register (`/restart`, `/sync_threads`); not classic-mode code
- `src/bot/utils/` -- formatting, HTML escaping, image extraction, error rendering (`error_messages.py`), working-directory tracking (`working_directory.py`), shared by both modes
- `src/claude/` -- Claude integration facade, SDK/CLI managers, session management, tool monitoring
- `src/projects/` -- Multi-project support: `registry.py` (YAML project config), `thread_manager.py` (Telegram topic sync/routing)
- `src/storage/` -- SQLite via aiosqlite, repository pattern (users, sessions, messages, tool_usage, audit_log, cost_tracking, project_threads)
- `src/security/` -- Multi-provider auth (whitelist + token), input validators (with optional `disable_security_patterns`), rate limiter, audit logging
- `src/events/` -- EventBus (async pub/sub), event types, AgentHandler, EventSecurityMiddleware
- `src/api/` -- FastAPI webhook server, GitHub HMAC-SHA256 + Bearer token auth
- `src/scheduler/` -- APScheduler cron jobs, persistent storage in SQLite
- `src/notifications/` -- NotificationService, rate-limited Telegram delivery

### Security Model

5-layer defense: authentication (whitelist/token) -> directory isolation (APPROVED_DIRECTORY + path traversal prevention) -> input validation (blocks `..`, `;`, `&&`, `$()`, etc.) -> rate limiting (token bucket) -> audit logging.

`SecurityValidator` blocks access to secrets (`.env`, `.ssh`, `id_rsa`, `.pem`) and dangerous shell patterns. Can be relaxed with `DISABLE_SECURITY_PATTERNS=true` (trusted environments only).

The `can_use_tool` callback (`src/claude/sdk_integration.py`) validates Claude's own tool calls *before* they execute: file paths for `Read`/`Write`/`Edit`/`MultiEdit`/`NotebookEdit`/`NotebookRead` against `APPROVED_DIRECTORY`, and `Bash` commands against the directory boundary.

The SDK consults this callback only when the Claude CLI sends a `can_use_tool` control request, and the CLI resolves allow rules first -- so a tool named in `CLAUDE_ALLOWED_TOOLS` is pre-approved and never reaches the callback. `ClaudeSDKManager.execute_command` therefore strips those guarded tools (`GUARDED_TOOLS`) from the `allowed_tools` it passes to the SDK -- including scoped rules like `Bash(git:*)`, matched by the tool they name -- and sets `autoAllowBashIfSandboxed` to `False`, whenever a `SecurityValidator` is wired. Without this the checks are silently inert (issue #219). `CLAUDE_ALLOWED_TOOLS` is enforced by a `PreToolUse` hook (`_make_tool_allowlist_hook`, issue #221), not by the callback: the CLI skips `can_use_tool` for calls that need no permission (read-only tools, `Task`/`Agent`, reads inside cwd), while hooks see every call, sub-agents' included. The hook denies unlisted tools, so removing a tool (guarded or not) disables it, and returns no decision for listed ones -- never `allow`, which would skip `can_use_tool`. Tools of MCP servers in `MCP_CONFIG_PATH` are allowed when `ENABLE_MCP=true`; `Task`/`Agent` are aliases. Unlisted tools, including ones a new CLI adds, fail closed.

`DISABLE_TOOL_VALIDATION=true` restores the fully permissive behaviour: no `allowed_tools`/`disallowed_tools` are sent, guarded tools are not routed through the callback, the allowlist is not enforced, and sandboxed Bash is auto-approved. Trusted environments only.

Optional interactive approval layer: when `INTERACTIVE_TOOL_APPROVAL=true`, tool calls matching `INTERACTIVE_TOOL_APPROVAL_TOOLS` (default `Bash,Write,Edit`) additionally require the user to click Allow/Deny on a Telegram inline keyboard before executing, after the static checks above pass. If the user doesn't respond within `INTERACTIVE_TOOL_APPROVAL_TIMEOUT_SECONDS` (default 60), `INTERACTIVE_TOOL_APPROVAL_TIMEOUT_ACTION` (default `deny`, fail closed; can be set to `allow`) decides the outcome. The SDK's `can_use_tool` hook is only consulted for tools *not* already present in `allowed_tools` (a listed tool is pre-approved by the CLI and never reaches the callback), so gated tools are automatically removed from the `allowed_tools` sent to the SDK while this is enabled.

"Allow for this session" (roadmap 1.4) adds a third button to that prompt. The grant is kept by the bot (`src/bot/utils/tool_grants.py`, `session_tool_grants` table keyed by Claude session id) and checked inside the approval callback, never sent to the CLI as a `PermissionUpdate` allow rule: a CLI allow rule pre-approves the tool, so its later calls would skip `can_use_tool` and the boundary checks with it. Shell grants are by first word and match only commands without shell operators; command wrappers (`sudo`, `sh`, `env`, ...) are never granted. Grants are loaded for the resumed session and written under the session id the run ends with.

`AskUserQuestion` is answered inside `can_use_tool` too (`src/bot/question_prompts.py`, roadmap 1.1): the callback returns `PermissionResultAllow(updated_input={..., "answers": {question: label}})`, multi-select labels comma-separated, so the tool is stripped from `allowed_tools` whenever the callback is wired. Agentic runs pass a `question_callback` that posts each question as an inline keyboard; a plain message sent while a question is open is taken as a typed answer. `askq:` callbacks and those typed answers bypass the sequential lock in `StopAwareUpdateProcessor`, since the run that asked holds it. Runs without a callback (webhooks, scheduler, classic mode) deny the call with a "nobody can answer, proceed" message. Time spent inside the question or approval callbacks is excluded from `CLAUDE_TIMEOUT_SECONDS` (`UserWaitClock`).

Plan mode (roadmap 1.2): `/plan <task>` runs with `permission_mode="plan"`. `ExitPlanMode` is resolved in `can_use_tool` like `AskUserQuestion` (both are in `INTERACTIVE_TOOLS`, stripped from `allowed_tools` whenever the callback is wired). The plan text comes from the `plan` field the CLI injects from Claude's plan file, falling back to reading `planFilePath` only inside `~/.claude/plans/`. Approve returns `PermissionResultAllow(updated_permissions=[setMode "default", session])`; it is "default", not `acceptEdits`, so guarded tools keep going through `can_use_tool` after approval. Revise denies with the user's feedback (Claude revises and calls `ExitPlanMode` again). Cancel, timeout, Stop or a failed prompt deny with `interrupt=True`. A call with no plan text is denied back to Claude (`PLAN_MISSING_MSG`) without asking the user. Plan mode is kept read-only by a `PreToolUse` hook (`_make_plan_mode_hook`), not by `can_use_tool`: the CLI still sends `Write`/`Edit` there in plan mode, and the callback would allow any path inside the approved directory. The hook denies `PLAN_BLOCKED_TOOLS` while the hook input's `permission_mode` is `plan` (Claude Code internal paths such as the plan file excepted). That mode comes from the CLI, so it also covers `EnterPlanMode`, which never reaches `can_use_tool`; `tests/live/test_cli_contract.py` checks both. The live tests (`tests/live/test_live_bot.py`) confirm against the real CLI that it leaves plan mode by itself on approval and that edits after approval still reach `can_use_tool`; the `setMode` pins that rather than enabling it. Every agentic run gets a `plan_callback` because Claude can enter plan mode by itself; runs without one (webhooks, scheduler) keep the CLI's default and allow the call.

Permission modes (roadmap 1.3): `/mode` stores a conversation mode (`src/bot/utils/permission_mode.py`, per topic via `thread_state` like `/effort`), which `run_modes()` translates for each run. It is never handed to the CLI as is: the CLI's `acceptEdits` and `auto` modes (and `bypassPermissions`) approve tool calls without a `can_use_tool` request, which makes the boundary checks inert; the live tests confirm this for `acceptEdits` (Write) and `auto` (Bash). So the bot's `acceptEdits` keeps the CLI in default mode and passes `accept_edits=True`, which makes `can_use_tool` skip only the approval prompt for `EDIT_TOOLS`. `auto` and `bypass` map to the CLI modes and are offered only with `DISABLE_TOOL_VALIDATION=true`. As a backstop, `execute_command` replaces any `permission_mode` or `plan_approved_mode` in `UNCHECKED_PERMISSION_MODES` with default while the boundary checks are active. `plan_approved_mode` is the mode an approved plan switches to: the conversation's (default for `default`/`acceptEdits`/`plan`). In a run that starts in plan mode, `accept_edits` applies only after `ExitPlanMode` is approved (`starts_in_plan_mode`); edits before that are denied by the plan-mode hook anyway.

Webhook authentication: GitHub HMAC-SHA256 signature verification, generic Bearer token for other providers, atomic deduplication via `webhook_events` table.

### Configuration

Settings loaded from environment variables via Pydantic Settings. Required: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `APPROVED_DIRECTORY`. Key optional: `ALLOWED_USERS` (comma-separated Telegram IDs), `ANTHROPIC_API_KEY`, `ENABLE_MCP`, `MCP_CONFIG_PATH`.

Agentic platform settings: `AGENTIC_MODE` (default true), `ENABLE_API_SERVER`, `API_SERVER_PORT` (default 8080), `GITHUB_WEBHOOK_SECRET`, `WEBHOOK_API_SECRET`, `ENABLE_SCHEDULER`, `NOTIFICATION_CHAT_IDS`.

Security relaxation (trusted environments only): `DISABLE_SECURITY_PATTERNS` (default false), `DISABLE_TOOL_VALIDATION` (default false).

Interactive tool approval: `INTERACTIVE_TOOL_APPROVAL` (default false), `INTERACTIVE_TOOL_APPROVAL_TOOLS` (default `Bash,Write,Edit`), `INTERACTIVE_TOOL_APPROVAL_TIMEOUT_SECONDS` (default 60), `INTERACTIVE_TOOL_APPROVAL_TIMEOUT_ACTION` (default `deny`).

Claude's questions and plans: `ASK_USER_QUESTION_TIMEOUT_SECONDS` (default 300), `PLAN_APPROVAL_TIMEOUT_SECONDS` (default 900), `DEFAULT_PERMISSION_MODE` (default `default`).

Multi-project topics: `ENABLE_PROJECT_THREADS` (default false), `PROJECT_THREADS_MODE` (`private`|`group`), `PROJECT_THREADS_CHAT_ID` (required for group mode), `PROJECTS_CONFIG_PATH` (path to YAML project registry), `PROJECT_THREADS_SYNC_ACTION_INTERVAL_SECONDS` (default `1.1`, set `0` to disable pacing). See `config/projects.example.yaml`.

Output verbosity: `VERBOSE_LEVEL` (default 1, range 0-2). Controls how much of Claude's background activity is shown to the user in real-time. 0 = quiet (only final response, typing indicator still active), 1 = normal (tool names + reasoning snippets shown during execution), 2 = detailed (tool names with input summaries + longer reasoning text). Users can override per-session via `/verbose 0|1|2`. A persistent typing indicator is refreshed every ~2 seconds at all levels.

Voice transcription: `ENABLE_VOICE_MESSAGES` (default true), `VOICE_PROVIDER` (`mistral`|`openai`|`local`, default `mistral`), `MISTRAL_API_KEY`, `OPENAI_API_KEY`, `VOICE_TRANSCRIPTION_MODEL`. For local provider: `WHISPER_CPP_BINARY_PATH`, `WHISPER_CPP_MODEL_PATH` (requires ffmpeg + whisper.cpp installed). Provider implementation is in `src/bot/features/voice_handler.py`.

Feature flags in `src/config/features.py` control: MCP, git integration, file uploads, quick actions, session export, image uploads, voice messages, conversation mode, agentic mode, API server, scheduler.

### DateTime Convention

All datetimes use timezone-aware UTC: `datetime.now(UTC)` (not `datetime.utcnow()`). SQLite adapters auto-convert TIMESTAMP/DATETIME columns to `datetime` objects via `detect_types=PARSE_DECLTYPES`. Model `from_row()` methods must guard `fromisoformat()` calls with `isinstance(val, str)` checks.

## Code Style

- Black (88 char line length), isort (black profile), flake8, mypy strict, autoflake for unused imports
- pytest-asyncio with `asyncio_mode = "auto"`
- structlog for all logging (JSON in prod, console in dev)
- Type hints required on all functions (`disallow_untyped_defs = true`)
- Use `datetime.now(UTC)` not `datetime.utcnow()` (deprecated)

## Adding a New Bot Command

### Agentic mode

Agentic mode commands: `/start`, `/new`, `/status`, `/verbose`, `/effort`, `/mode`, `/plan`, `/repo`, `/restart`. If `ENABLE_PROJECT_THREADS=true`: `/sync_threads`. To add a new command:

1. Add handler function in `src/bot/orchestrator.py`
2. Register in `MessageOrchestrator._register_agentic_handlers()`
3. Add to `MessageOrchestrator.get_bot_commands()` for Telegram's command menu
4. Add audit logging for the command

### Classic mode

Classic mode is scheduled for removal in 2.0 (roadmap item 4.1). Agentic code must not import from `src/bot/handlers/`: anything both modes need lives in `src/bot/commands.py` or `src/bot/utils/`, and `tests/unit/test_bot/test_agentic_imports.py` fails if `orchestrator.py` gains another `from .handlers` import.

1. Add handler function in `src/bot/handlers/command.py`
2. Register in `MessageOrchestrator._register_classic_handlers()`
3. Add to `MessageOrchestrator.get_bot_commands()` for Telegram's command menu
4. Add audit logging for the command
