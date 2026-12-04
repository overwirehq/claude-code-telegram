## Description

<!-- What changes and why. One feature or fix per pull request; open an issue first for anything larger than about 400 lines. -->

## Related issue

Closes #

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Breaking change (documented in CHANGELOG under "Changed" or "Removed")
- [ ] Documentation or tooling only

## How it was tested

<!-- Automated tests are required for behaviour changes; a change to the Claude integration needs a test in tests/boundary. Say what you ran against a real Telegram bot by hand, because the test suite cannot exercise Telegram end to end. -->

- [ ] Tests added or updated
- [ ] `make test` and `make lint` pass locally
- [ ] Tested by hand against a running bot: <!-- what you did -->

## Checklist

- [ ] One concern per PR; unrelated changes are split out
- [ ] `CHANGELOG.md` has an entry under `[Unreleased]`
- [ ] If `pyproject.toml` dependencies changed, `poetry lock` was run and the updated `poetry.lock` is committed
- [ ] Documentation updated (`README.md`, `docs/`, `.env.example`, `CLAUDE.md`) where settings or commands changed
- [ ] New settings default to current behaviour
- [ ] If AI tools helped write this change, I reviewed every line and the hand-testing above is mine
