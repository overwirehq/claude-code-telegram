"""Test harness for the boundary between the bot and the Claude Code CLI.

``fake_cli`` replaces the CLI subprocess underneath a *real*
``ClaudeSDKClient``, so tests exercise our code, the SDK's control protocol and
the SDK's own argv building -- everything except the CLI process itself.

``recorder`` captures what the real CLI emits so scenarios can be refreshed
from a live run instead of written by hand. See ``tests/harness/README.md``.
"""
