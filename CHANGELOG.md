# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **"Allow for this session" on tool-approval prompts** (roadmap 1.4): the Allow/Deny prompt gains a third button that allows the call and every later call like it for the rest of the Claude session. Non-shell tools are granted by name (`Write`); shell commands by their first word (`git …`), and only simple ones: a command with shell operators (`;`, `&&`, `|`, `$(…)`, redirects) is never covered and still prompts, and wrappers that run another command (`sudo`, `sh`, `env`, `xargs`…) get no session button. Grants are stored per Claude session in a new `session_tool_grants` table, so they survive a bot restart and `/new` starts without any. They are checked by the bot after `can_use_tool`'s path and Bash boundary checks, not handed to the CLI as allow rules (which would pre-approve the tool and skip those checks), so a grant only removes the prompt
- **Permission modes per conversation: `/mode`** (roadmap 1.3): `/mode` shows the current mode with a button per mode, `/mode <name>` sets it, `/status` and the "Working…" message show it (the progress message names any mode but default). Stored per conversation and per project topic, like `/effort`; `DEFAULT_PERMISSION_MODE` sets the starting mode. Modes: `default`; `acceptEdits`, where file edits run without the approval prompt and Bash still asks; `plan`, where every message gets a plan to approve first; and, only with `DISABLE_TOOL_VALIDATION=true`, `auto` and `bypass`. The CLI's own acceptEdits and auto modes approve tool calls without a `can_use_tool` request, which would switch off the `APPROVED_DIRECTORY` and Bash boundary checks, so `acceptEdits` is done by the bot with the CLI left in default mode (edits skip only the prompt, never the path check), and `execute_command` refuses `acceptEdits`, `auto` and `bypassPermissions` while validation is on, whatever the caller asks for. A live test confirms the real CLI runs a gated Bash call in auto mode without asking. After `/plan` is approved the run returns to the conversation's mode rather than always to default. In an `acceptEdits` conversation, `/plan` skips the edit prompt only once the plan is approved. Photo, voice and document runs now follow the mode and get the plan reviewer too
- **Plan mode with plan approval: `/plan <task>`** (roadmap 1.2): Claude explores the code read-only and submits a plan, which the bot posts in full with **Approve** and **Cancel** buttons. Approve lets Claude carry the plan out in the same run; a message sent while the prompt is open goes back to Claude as revision feedback, and it submits a revised plan; Cancel, Stop or `PLAN_APPROVAL_TIMEOUT_SECONDS` (default 900) end the run with nothing changed. After approval the session switches to `default` permission mode, not `acceptEdits`, so the `APPROVED_DIRECTORY` and Bash boundary checks and interactive approval still apply to every edit. Plans Claude submits after entering plan mode on its own, during an ordinary message, are reviewed the same way. A submission with no plan text (Claude sometimes calls `ExitPlanMode` before writing its plan file) is sent straight back to Claude instead of asking the user to approve an empty plan. Until a plan is approved, a `PreToolUse` hook denies `Write`, `Edit`, `MultiEdit` and `NotebookEdit` (the CLI still sends them to `can_use_tool` in plan mode, which would allow any path inside `APPROVED_DIRECTORY`); it reads the mode from the CLI, so plan mode Claude enters by itself is covered too. Claude's plan file in `~/.claude/plans/` stays writable
- **Claude's questions can be answered from Telegram** (roadmap 1.1): when Claude calls `AskUserQuestion` in agentic mode, each question is posted with one inline button per option (multi-select questions toggle checkmarks and finish with "Done"), and a plain message sent while a question is open answers it in your own words. The answers go back to Claude as the tool result, so it carries on with them instead of stalling or guessing. "Let Claude decide", the Stop button or `ASK_USER_QUESTION_TIMEOUT_SECONDS` (default 300) leave the questions unanswered, and Claude is told to proceed on its own judgment; webhook and scheduled runs, which have nobody to ask, get the same instruction. `AskUserQuestion` joins the default `CLAUDE_ALLOWED_TOOLS`; a custom list needs it added to use the feature

### Changed
- **Waiting on the user no longer counts toward `CLAUDE_TIMEOUT_SECONDS`**: time a run spends waiting for an answer to one of Claude's questions, or for an Allow/Deny click on an interactive approval prompt, is excluded from the run timeout, so a prompt answered after a few minutes no longer kills the run that asked it
- **`CLAUDE_ALLOWED_TOOLS` is now enforced** (#221): a tool left off the list used to fall through to `can_use_tool`, which allowed it. A `PreToolUse` hook now denies every unlisted tool, in the main conversation and in sub-agents, and the denial is shown in the blocked-calls footer. **This fails closed, including for tools a newer Claude Code CLI introduces**: if you set a custom `CLAUDE_ALLOWED_TOOLS`, or run a CLI newer than the one the SDK bundles, check that every tool you rely on is listed. Tools of MCP servers in `MCP_CONFIG_PATH` stay allowed while `ENABLE_MCP=true`, `Task` and `Agent` count as the same tool, and a scoped rule such as `Bash(git:*)` lists its base tool. `EnterPlanMode` and `ExitPlanMode` are never denied, so plan mode works without listing them. `DISABLE_TOOL_VALIDATION=true` turns the check off
- **The default `CLAUDE_ALLOWED_TOOLS` gains `TaskStop`, `BashOutput` and `KillShell`**, so background shells keep working now that the list is enforced

## [1.9.0] - 2026-12-04

Minor release: `/effort` and reply/quote context are new behaviour. It also
carries a security fix: scoped allow rules such as `Bash(git:*)` in
`CLAUDE_ALLOWED_TOOLS` no longer skip the `APPROVED_DIRECTORY` and Bash
boundary checks (#244). Anyone who sets scoped rules there should upgrade.

### Added
- **Per-conversation Claude effort**: `/effort low|medium|high|xhigh|max` sets the Agent SDK's reasoning effort for the current conversation, `/effort default` restores the SDK default, and `/status` shows the active value. The override reaches text, document, photo, voice, continue and quick-action runs in both agentic and classic mode, including project-topic state (#233)
- **Reply and quote context reaches Claude**: replying to a message, or to a highlighted fragment of one, now prepends the quoted text to the prompt under a `Quoted message (reference only):` label, so Claude sees what the reply refers to and treats it as material to read rather than instructions (#194)
- **A test harness for the boundary between the bot and the Claude Code CLI** (#234): every test that touched the SDK used to patch `ClaudeSDKClient` out entirely, so the suite proved our types matched the SDK's and nothing about what the CLI was told or how it answered — the gap #219, #221 and #244 all lived in. `tests/harness/fake_cli.py` now replaces only the CLI subprocess under a real `ClaudeSDKClient`, so the SDK's own argv building, initialize handshake and `can_use_tool` round trip run for real, and the fake resolves each tool call the way the CLI would (PreToolUse hooks, deny and allow rules, reads inside the working directory, sandboxed Bash, then `can_use_tool`). `tests/boundary/` uses it for tool-permission routing, the file and Bash boundaries, interactive approval, stop, timeout, retry, streaming and how runs end; it runs in the normal suite. Open bugs are pinned as strict xfails — #221, #240 and #244 — and each of the open PRs for them (#245, #240, #246, #247) turns exactly its own test green and nothing else. `tests/live/` runs the same kind of checks against the real bundled CLI, plus contract tests for each assumption the fake makes; it is opt-in (`make test-live`) and runs nightly and on SDK bumps in `.github/workflows/live-cli.yml`. `tests/harness/recorder.py` refreshes the replay scenarios from a live run
- **Blocked tool calls are reported to the user**: `ResultMessage.permission_denials` is now surfaced as a footer line listing what was refused and its most identifying argument, e.g. `🚫 2 tool calls were blocked: Write(/etc/hosts), Bash(cd /)`. This bot generates those denials itself — every `APPROVED_DIRECTORY` rejection, every Bash boundary violation, every Deny on an interactive approval prompt — and until now the only account of them a user saw was Claude's own narration of what it thought had happened, which is not authoritative. The line appears on successful runs too, since a denial does not by itself end a run
- **`stop_reason`, `terminal_reason` and `errors` on `ClaudeResponse`**: the remaining stop-reason fields the 0.2 SDK added are captured and written to the structlog event for any run that did not end cleanly, so the reason is in the logs even where it is not worth showing in Telegram. They are not persisted yet; that is a `claude_interactions` schema change

### Changed
- **Agentic mode no longer imports from the classic handlers**: `src/bot/orchestrator.py` pulled `_format_error_message` and `_update_working_directory_from_claude_response` out of `src/bot/handlers/message.py` at seven call sites, and registered `restart_command` and `sync_threads` from `src/bot/handlers/command.py`, which is what made classic mode undeletable. The two helpers now live in `src/bot/utils/error_messages.py` and `src/bot/utils/working_directory.py`; the two commands, which both modes register, live in `src/bot/commands.py`. Classic mode imports all four from the new homes, so nothing changes for either mode. The only `from .handlers` import left in the orchestrator is the classic registration inside `_register_classic_handlers`, and a new test walks the orchestrator's AST so another one cannot slip back in. This is the groundwork for classic-mode removal, roadmap item 4.1 in `docs/ROADMAP-v2.md`

### Fixed
- **Scoped allow rules no longer skip the safety checks**: a rule such as `Bash(git:*)`, `Read(//etc/**)` or `Write(*)` in `CLAUDE_ALLOWED_TOOLS` was passed to the CLI unchanged, because guarded tools were stripped by exact name. The CLI pre-approved every call the rule matched, so the `APPROVED_DIRECTORY` and Bash boundary checks and the interactive approval prompt never ran. Allow rules are now matched by the tool they name, so those calls reach `can_use_tool`, which allows them only if they pass validation. Nothing becomes more permissive (#244)
- **OpenRouter empty-result fallback**: Anthropic-compatible providers that return an empty `ResultMessage.result` now fall back to the text in `AssistantMessage` instead of producing "No content to display" (#171)
- **A run that stops early no longer reports success**: Claude produces no final text when the CLI kills a run at the turn limit, so the bot fell through to its "✅ Task completed" placeholder and told the user the work was done. A run that died at turn 10 mid-task and a run that finished were indistinguishable in Telegram (#172). `ResultMessage.subtype` is now read alongside the cost and session id, the placeholder claims completion only for `success`, and the reply carries a footer saying why the run ended — turn limit, cost budget, cancellation, or an unrecognised reason named by its raw subtype — with the turn count and a prompt to send another message to continue. Every place the bot renders a Claude reply carries it — typed messages, document, photo and voice input in agentic mode, the same four in classic mode, `/continue`, the Continue Session button and the quick-action buttons, whose `✅ … Complete` heading now reads `⚠️ … Stopped` when the run was cut short. Webhook-triggered and scheduled runs carry it too: nobody is watching those, so the reason a nightly job came back short is the whole of what its notification can say about it (#230)
- **`ClaudeResponse.num_turns` is the turn count the CLI reports**: it was derived by counting `UserMessage` and `AssistantMessage` objects, which over-reports — every tool result arrives as another user message — so a run stopped at turn 10 could be recorded as having taken roughly twice that. It only reached the logs and the session store before; the stop-reason footer now shows it to the user, which made the approximation worth removing. `ResultMessage.num_turns` is used where the CLI supplies it, with the message count kept as the fallback for a result that carries none
- **Inline code spans accept backtick runs of any length**: `markdown_to_telegram_html` matched a code span only between single backticks with no backtick inside, so ``` ``a`b`` ``` rendered as the span `a` followed by loose text. A run of N backticks now opens a span that closes on a run of N, and one space is stripped from each end when both are present, as CommonMark specifies. Pairing the runs is done by scanning rather than by a backreferencing regex: `` (`+)([^\n]*?)\1 `` re-scans the rest of the line for every opener that never closes, which is superlinear on a reply whose backtick runs are all of different lengths — 2.5 seconds on a 256KB reply, on the event loop, against under a millisecond for the scan. This is what lets the blocked-tool-call line print an argument containing backticks: `` Bash(`echo `whoami``) `` names the command that was actually refused, where dropping the backticks would have named a different one
- **The Claude review workflow posts one review per pull request instead of one per push**: the job reruns on every `synchronize` and posted a fresh comment each time, so #236 collected nine full reviews in four and a half hours, each restating what the last had already settled. `use_sticky_comment` was set but does nothing here — it only applies to the action's tag mode, and this workflow supplies `prompt`, so the action posts nothing itself and the review is whatever the prompt tells Claude to post. The prompt now edits its own previous comment with `gh pr comment --edit-last --create-if-none`, so the pull request carries one review at the current head and GitHub keeps the superseded text in the comment's edit history. The inert input is removed rather than left to look load-bearing
- **The review reports only what should block the merge**: most of the length of those nine reviews was praise, an account of what had been checked, and cosmetic nits ("after 1 turns"), and every nit drew another push, which triggered another review — that loop, not the reviewing, was the spam. The prompt now names what qualifies (a security regression, a bug, an untested behaviour change, a missing setting or CHANGELOG entry) and rules out the rest, including anything `black`, `isort` or `flake8` already gates, and findings that cannot be confirmed from the code. It also reads its own previous review first so it does not repeat itself, but what settles a finding is the code at the current head rather than a reply claiming a fix: the replies are contributor-authored and untrusted like the rest of the pull request, so an earlier finding is re-checked against the diff and raised again unchanged when the code does not carry the claimed fix
- **The `review` check no longer fails red on every fork pull request**: `actions/checkout@v6` refuses to check out fork PR code from a `pull_request_target` workflow unless `allow-unsafe-pr-checkout: true` is set, so a fork PR died in about 9 seconds before reading any code, and `allowed_non_write_users: "*"` from #228 was doing nothing for the outside contributors who are most of this repository's traffic. Opting in was the wrong fix: the Claude CLI reads `.claude/settings.json` from the tree it runs in, so a fork that added a hook there would execute it with the job's secrets in the environment, and the action's secret scrubbing is documented as best-effort — the read-only tool allowlist is no boundary against that, because a hook does not go through it. The checkout now takes the pull request head only for an in-repo branch and the *base* commit for a fork, so fork code is never fetched. The reviewer takes the change from `gh pr diff`, which needs no checkout, and uses the working tree for surrounding context; the prompt states which case it is in, so it cannot mistake a file that predates the change for evidence that something is missing. `CLAUDE.md` is now read from the base branch too, so a fork can no longer edit the file the prompt sends the reviewer to read
- **The `review` check no longer goes red when the reviewer runs out of turns**: exhausting `--max-turns` is not a graceful stop — the action exits with no output, so the check fails and reads like the pull request is broken, which is what happened on #236 once its diff reached thirteen files. The narrower prompt above is the fix; the ceiling also moves from 40 to 80 for headroom

## [1.8.0] - 2026-09-22

Released as a minor rather than a patch: `claude-agent-sdk` moves from the 0.1
line to the 0.2 line, and the Claude Code CLI bundled with it goes from 2.1.49
to 2.1.277. Behaviour is unchanged for a default install, but that is a large
enough step under the bot to be worth its own version. This is the first item
of M0 in `docs/ROADMAP-v2.md`, which plans to ship as 1.8.

### Documentation
- **v2 roadmap**: `docs/ROADMAP-v2.md` plans the 2.0 release (SDK 0.2, interactive permission and question UX, per-conversation concurrency, session browser, classic-mode removal, container distribution), scoped to work not already covered by open pull requests
- **Community files**: issue forms (bug, feature, question), a pull request template with a hand-testing section, `CODEOWNERS`, `MAINTAINERS.md` (roles, one-week response promise, label set, path to maintainership), a Contributor Covenant 2.1 `CODE_OF_CONDUCT.md`, and a rewritten `CONTRIBUTING.md` (PR scope rules, AI-assisted contribution policy, current project layout)

### Changed
- **`claude-agent-sdk` moved from `^0.1.39` to `^0.2.157`**: PyPI yanked 0.1.39 for deletion on or after 2026-09-19, and since #224 both `ci.yml` and `release.yml` install from the committed lock, so the deletion would have broken every build and every release. The lock delta is one package; the SDK's new requirements (`jsonschema`, `sniffio`, a narrower `mcp` range) are all already satisfied by packages the lock carries, so nothing else moved. The Python API is a clean widening: every symbol `src/claude/sdk_integration.py` imports still exists, the three private ones included, and `ClaudeAgentOptions` only widened two annotations the bot either passes a plain `str` for or never sets. The bundled Claude Code CLI goes from 2.1.49 to 2.1.277
- **Repository moved to the `overwirehq` organisation**: the canonical location is now `github.com/overwirehq/claude-code-telegram`. GitHub redirects the old URLs, but every link in the README, docs, issue templates and packaging metadata has been updated. Existing clones keep working; `git remote set-url origin https://github.com/overwirehq/claude-code-telegram.git` points one at the new location directly

### Fixed
- **The review workflow no longer fails red on pull requests opened by a bot**: `anthropics/claude-code-action` refuses a bot-initiated run unless `allowed_bots` names the account, and it fails the job rather than skipping it, so the `review` check died in about 20 seconds with `Workflow initiated by non-human actor` before reading any code — the same shape of misleading red check that #227/#228 fixed for `Invalid OIDC token`, at a different gate in the same action. `allowed_bots` now names `claude[bot]`, and the job condition admits a bot-opened pull request only when its branch lives in this repository, which takes write access to push. Commit author fields are deliberately not the check: `git commit --author` sets them to any name and address. Any other bot, and any bot pull request from a fork, now skips instead of failing. Pull requests from human contributors are unchanged, forks included
- **`CLAUDE_ALLOWED_TOOLS`/`CLAUDE_DISALLOWED_TOOLS` unset no longer breaks the SDK connection**: both settings are `Optional`, and `execute_command` passed `None` straight through to `ClaudeAgentOptions`, which declares them as `list[str]`. 0.1.x tolerated that with a truthiness check; 0.2 does not — the transport calls `list(options.allowed_tools)` and a new connect-time shadowing check iterates the same list, so `None` raised `TypeError` before the CLI even started. Both values are now normalised to a list on every path, which leaves behaviour unchanged (`[]` and `None` are both falsy, so the CLI omits the flags either way)
- **The Claude Code Review workflow runs again**: every run since 2026-02-19 died in about 30 seconds with `Invalid OIDC token`, before reading any code, and left a misleading red `review` check on each PR. The action mints its GitHub token by trading the Actions OIDC token with Anthropic, which requires the Claude GitHub App on the repository; that exchange returned `401`. The workflow now passes the built-in `GITHUB_TOKEN` as `github_token`, which skips the exchange, and drops the `id-token: write` permission it no longer needs. Checkout uses the PR head instead of `refs/pull/N/merge`, which GitHub computes asynchronously and drops on conflicted PRs. The review now also runs on pull requests from outside contributors, who are most of this repository's traffic: the action otherwise refuses any actor without write access, so `allowed_non_write_users` is set. That puts untrusted PR content in the prompt, so the read-only tool allowlist — no `Write`, `Edit`, `WebFetch` or arbitrary `Bash` — is the boundary, and the prompt now states that PR content is data rather than instructions. The model is pinned to Sonnet, which was already the default.
- **CI now catches lockfile drift**: the `lint` and `test` jobs ran `poetry lock && poetry install`, which regenerated `poetry.lock` in place. A `pyproject.toml` dependency change with a stale lock therefore passed every PR and failed only at release time, as it did for v1.7.0 (#196). Both jobs now verify the lock with `poetry check --lock` and install from the committed lock, so CI tests the dependency set that actually ships rather than resolving a fresh one on every run.
- **Green test suite**: `test_allowed_tools_none_unaffected_by_approval_filter` asserted that `allowed_tools` is `None` under `DISABLE_TOOL_VALIDATION`, but #206 had already changed that value to `[]` for type correctness. #217 was written against a base without #206, so the collision only surfaced once both were on `main`, leaving the default branch red. The expectation is now `[]`, and the test is renamed to say so
- **Project URLs**: the Homepage, Repository and Documentation links in `pyproject.toml` pointed at `github.com/richardatkinson/...`, an owner unrelated to this project, so `pip show` and any future PyPI listing linked to the wrong place

### Added
- **Dependabot**: weekly PRs for `claude-agent-sdk`, `python-telegram-bot` and `anthropic`; monthly grouped PRs for other Python dependencies and GitHub Actions
- **Claude Code Review workflow**: read-only first-pass review comment on every non-draft pull request, including fork PRs. Requires the `CLAUDE_CODE_OAUTH_TOKEN` (or `ANTHROPIC_API_KEY`) repository secret

## [1.7.0] - 2026-09-11

Released as a minor rather than a patch: the security fix below changes runtime
behaviour for every deployment. See the upgrade note under **Changed**.

### Security
- **Tool boundary checks now actually run** (#220, closes #219). The `can_use_tool` callback enforces the `APPROVED_DIRECTORY` boundary on Claude's own tool calls, but the SDK only consults it when the Claude CLI sends a `can_use_tool` control request — and the CLI resolves allow rules first, so any tool named in `CLAUDE_ALLOWED_TOOLS` was pre-approved and never reached it. Since the default list contains `Read`, `Write`, `Edit` and `Bash`, the checks were silently inert on every default install. Guarded tools are now stripped from the `allowed_tools` passed to the SDK, and `autoAllowBashIfSandboxed` — a second, independent bypass — is disabled whenever the checks are meant to run. Guarding also now covers `MultiEdit`, `NotebookEdit` and `NotebookRead`, which were never included.

### Changed
- **Upgrade note for #220**: tool calls targeting paths outside `APPROVED_DIRECTORY` are now denied where they previously succeeded. This restores the behaviour the documentation always described, but it is a real change for any deployment that relied on the gap. Routing each guarded call through the callback also adds one control-request round trip per call. `DISABLE_TOOL_VALIDATION=true` restores the previous permissive behaviour for trusted environments.
- **Known limitation**: `CLAUDE_ALLOWED_TOOLS` does not block tools left off the list — unlisted tools reach the callback, which allows anything passing its boundary checks. `CLAUDE_DISALLOWED_TOOLS` is the only setting that denies a tool. Tracked in [#221](https://github.com/overwirehq/claude-code-telegram/issues/221); `SECURITY.md` and `docs/tools.md` now describe the actual behaviour.

### Fixed
- **Polling no longer dies permanently**: a `getUpdates` request torn down mid-flight (unstable network, proxy or tunnel drop) left its connection checked out of a pool holding exactly one, so every later poll failed with "Pool timeout" and never recovered, even after the network came back (#214, closes #213)
- **Startup failures exit instead of hanging**: a `ConfigurationError` during startup left aiosqlite's non-daemon threads running, so `sys.exit(1)` blocked forever in `wait_for_thread_shutdown()` and the process hung rather than exiting — which supervisors read as a healthy service (#212, closes #211)
- **Webhook mode works**: `run_webhook()` manages its own event loop and raised "Cannot close a running event loop" when called inside `asyncio.run()`. Now uses `start_webhook()`, and `pyproject.toml` declares the `webhooks` extra the path requires (#196)
- **Scheduled jobs no longer block the event bus**: `AgentHandler` awaited Claude inline, so a scheduled job stalled every other event until it finished. Jobs now run as background tasks under a concurrency limit (#177, closes #174)
- **Scheduler no longer drops missed jobs**: APScheduler's default `misfire_grace_time` silently discarded jobs that fired while a long Claude command was running. Now set to `None` with `coalesce` enabled (#178, closes #175)
- **Tool lists are typed correctly**: `DISABLE_TOOL_VALIDATION=true` passes `[]` rather than `None` for allowed/disallowed tools, matching the `list[str]` that `ClaudeAgentOptions` declares. Both values are falsy so the CLI omits the flags either way; behaviour is unchanged (#206)

## [1.6.1] - 2026-09-11

### Security
- **Proxy credentials no longer logged**: `HTTPS_PROXY`/`HTTP_PROXY` URLs of the form `scheme://user:pass@host` had their password written to the structured logs in plaintext. The password is now masked before logging, keeping the scheme, user and host readable (#218, closes #169)

### Documentation
- **Security reporting channel**: `SECURITY.md` advertised no working private disclosure channel — the contact line was still a template placeholder. Reporters are now directed to GitHub Security Advisories. Requires private vulnerability reporting to be enabled on the repository (#218, closes #215)
- **Corrected security policy claims**: the supported-versions table listed `0.1.x`, and token-based auth was listed as "implemented and active" despite still being backed by `InMemoryTokenStorage`. Token auth is now documented as a known gap pointing at #58, with `ALLOWED_USERS` named as the access control to use (#218)

## [1.6.0] - 2026-03-30

### Added
- **Image/screenshot analysis**: Images sent to the bot are now passed as multimodal content blocks via the SDK, enabling Claude to actually see and analyze them (#168, closes #137)
- **Exponential backoff retry**: Transient `CLIConnectionError` failures are automatically retried with exponential backoff (1s → 3s → 9s, capped at 30s). MCP config errors and timeouts are correctly excluded (#170, closes #60)
- **Local whisper.cpp voice transcription**: New `VOICE_PROVIDER=local` option for offline voice transcription via whisper.cpp + ffmpeg. No API keys required (#158)
- **`make run-watch`**: Auto-restart during development via watchfiles (#158)
- **Inline Stop button**: Cancel running Claude requests with a ⏹ button in the progress message (#122)
- **Slash command passthrough**: Unknown `/commands` in agentic mode are forwarded to Claude as prompts (#131)
- **Proxy support**: Explicit proxy configuration for httpx client via `HTTPS_PROXY`/`HTTP_PROXY` env vars (#166)

### Fixed
- **Empty responses**: "(No content to display)" after tool-heavy tasks — added missing `StreamUpdate` helper methods, fixed `ConversationEnhancer` call signature, and added fallback for tool-only responses (#136, closes #135)
- **ThinkingBlock raw output**: `ThinkingBlock` objects no longer print as raw Python objects — proper `isinstance` checks extract `.thinking` text (#162, closes #161)

## [1.5.0] - 2026-03-04

### Added
- **Voice Message Transcription**: Send voice messages for automatic transcription and Claude processing. Dual provider support: Mistral Voxtral (default) and OpenAI Whisper (#106)
- **`/restart` command**: Restart bot process from Telegram, plus `set_my_commands` timing fix for reliable command registration on startup (#112)
- **Streaming partial responses**: Stream Claude's output in real-time via Telegram `sendMessageDraft` API. Enable with `ENABLE_STREAM_DRAFTS=true` (#123)

### Fixed
- **`/actions` crash**: Corrected `SessionModel` constructor argument in `get_suggestions` (#125, closes #119)
- **Model config ignored**: `claude_model` setting now passed to SDK `ClaudeAgentOptions`. Default deferred to CLI instead of hardcoded sonnet (#121)

### Documentation
- Linux `aiolimiter` DBus installation workaround (#124)

## [1.4.0] - 2026-02-27

### Added
- **Outbound image support**: Claude can now auto-detect and send images to Telegram, plus MCP `send_image_to_user` tool (#99)
- **CLAUDE.md loading**: Project-level CLAUDE.md files are loaded from the working directory and appended to the system prompt
- **Configurable reply quoting**: `REPLY_QUOTE` setting controls message quoting behavior, centralized via PTB Defaults (#111)
- **`max_budget_usd` cost cap**: Per-request cost limit passed to SDK via `ClaudeAgentOptions` (#95)
- **`Skill` and `AskUserQuestion`** added to default allowed tools (#85, #87)
- **Documentation site**: Docs index and README linking (#92)

### Changed
- **ToolMonitor replaced with SDK `can_use_tool` callback**: Security validation now uses the native SDK hook instead of a custom wrapper. `SecurityValidator` wired directly into `ClaudeAgentOptions.can_use_tool` (#62)
- **`DISABLE_TOOL_VALIDATION=true`** now passes `allowed_tools=None` to the SDK, fully bypassing tool name validation
- **Phase 5 cleanup**: `src/claude/` reduced from 2,774 to 1,316 lines (#96)
- **PTB `AIORateLimiter`** replaces manual sync-local `RetryAfter` retry (#86)
- **Project thread sync throttling**: Configurable `PROJECT_THREADS_SYNC_ACTION_INTERVAL_SECONDS` to avoid Telegram API rate limits (#84)
- **GitHub Actions upgraded** to latest versions for Node 24 compatibility (#67, #68)

### Fixed
- **Empty `CLAUDE_CLI_PATH` causing Permission denied**: Empty string coerced to `None` so SDK auto-discovers the CLI
- **Session resume failing** with generic exit code 1 (#94)
- **Progress message deletion crash**: Bot no longer stops mid-response when progress message deletion fails (#107)
- **General topic routing**: Messages in the General topic of forum supergroups now route correctly (#110)
- **Session ownership enforcement**: `load_session` and `get_or_create_session` now validate ownership (#83)
- **Bash boundary enforcement**: `cd` and chained commands checked against directory boundary (#69)
- **Handler robustness**: Potential `UnboundLocalError` resolved in message handlers (#66)
- **Claude Code internal paths**: `~/.claude/plans/` and `todos/` allowed in tool validation (#89)
- **`Topic_not_modified` treated as success** in topic sync instead of raising an error
- **Test fixes**: `is_forum=False` set on MagicMock chats to prevent test failures (#110)

### Previously Added
- **Agentic Mode** (default interaction model):
  - `MessageOrchestrator` routes messages to agentic (3 commands) or classic (13 commands) handlers based on `AGENTIC_MODE` setting
  - Natural language conversation with Claude -- no terminal commands needed
  - Automatic session persistence per user/project directory
- **Event-Driven Platform**:
  - `EventBus` -- async pub/sub system with typed event subscriptions (UserMessage, Webhook, Scheduled, AgentResponse)
  - `AgentHandler` -- bridges events to `ClaudeIntegration.run_command()` for webhook and scheduled event processing
  - `EventSecurityMiddleware` -- validates events before handler processing
- **Webhook API Server** (FastAPI):
  - `POST /webhooks/{provider}` endpoint for GitHub, Notion, and generic providers
  - GitHub HMAC-SHA256 signature verification
  - Generic Bearer token authentication
  - Atomic deduplication via `webhook_events` table
  - Health check at `GET /health`
- **Job Scheduler** (APScheduler):
  - Cron-based job scheduling with persistent storage in `scheduled_jobs` table
  - Jobs publish `ScheduledEvent` to event bus on trigger
  - Add, remove, and list jobs programmatically
- **Notification Service**:
  - Subscribes to `AgentResponseEvent` for Telegram delivery
  - Per-chat rate limiting (1 msg/sec) to respect Telegram limits
  - Message splitting at 4096 char boundary
  - Broadcast to configurable default chat IDs
- **Database Migration 3**: `scheduled_jobs` and `webhook_events` tables, WAL mode enabled
- **Automatic Session Resumption**: Sessions are now automatically resumed per user+directory
  - SDK integration passes `resume` parameter to Claude Code for real session continuity
  - Session IDs extracted from Claude's `ResultMessage` instead of generated locally
  - `/cd` looks up and resumes existing sessions for the target directory
  - Auto-resume from SQLite database survives bot restarts
  - Graceful fallback to fresh session when resume fails
  - `/new` and `/end` are the only ways to explicitly clear session context

### Recently Completed

#### Storage Layer Implementation (TODO-6) - 2025-06-06
- **SQLite Database with Complete Schema**:
  - 7 core tables: users, sessions, messages, tool_usage, audit_log, user_tokens, cost_tracking
  - Foreign key relationships and proper indexing for performance
  - Migration system with schema versioning and automatic upgrades
  - Connection pooling for efficient database resource management
- **Repository Pattern Data Access Layer**:
  - UserRepository, SessionRepository, MessageRepository, ToolUsageRepository
  - AuditLogRepository, CostTrackingRepository, AnalyticsRepository
- **Persistent Session Management**:
  - SQLiteSessionStorage replacing in-memory storage
  - Session persistence across bot restarts and deployments
- **Analytics and Reporting System**:
  - User dashboards with usage statistics and cost tracking
  - Admin dashboards with system-wide analytics

#### Telegram Bot Core (TODO-4) - 2025-06-06
- Complete Telegram bot with command routing, message parsing, inline keyboards
- Navigation commands: /cd, /ls, /pwd for directory management
- Session commands: /new, /continue, /status for Claude sessions
- File upload support, progress indicators, response formatting

#### Claude Code Integration (TODO-5) - 2025-06-06
- Async process execution with timeout handling
- Session state management and cross-conversation continuity
- Streaming JSON output parsing, tool call extraction
- Cost tracking and usage monitoring

#### Authentication & Security Framework (TODO-3) - 2025-06-05
- Multi-provider authentication (whitelist + token)
- Rate limiting with token bucket algorithm
- Input validation, path traversal prevention
- Security audit logging with risk assessment
- Bot middleware framework (auth, rate limit, security, burst protection)

## [0.1.0] - 2025-06-05

### Added

#### Project Foundation (TODO-1)
- Complete project structure with Poetry dependency management
- Exception hierarchy, structured logging, testing framework
- Code quality tools: Black, isort, flake8, mypy with strict settings

#### Configuration System (TODO-2)
- Pydantic Settings v2 with environment variable loading
- Environment-specific overrides (development, testing, production)
- Feature flags system for dynamic functionality control
- Comprehensive validation with cross-field dependencies

## Development Status

- **TODO-1**: Project Structure & Core Setup -- Complete
- **TODO-2**: Configuration Management -- Complete
- **TODO-3**: Authentication & Security Framework -- Complete
- **TODO-4**: Telegram Bot Core -- Complete
- **TODO-5**: Claude Code Integration -- Complete
- **TODO-6**: Storage & Persistence -- Complete
- **TODO-7**: Advanced Features -- Complete (agentic platform, webhooks, scheduler, notifications)
- **TODO-8**: Complete Testing Suite -- In progress
- **TODO-9**: Deployment & Documentation -- In progress
