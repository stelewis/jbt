# Local Workflows

Core contributor commands for day-to-day work.

## Environment setup

- `uv sync --locked --python 3.14`
- `uv run --locked prek install`

Create or update the developer environment from the committed, reviewed `uv.lock` without silently re-resolving dependencies. Supported Python is 3.14 or later; `uv` may select an installed interpreter or provision one.

Use `uv run --locked jbt build --root <synthetic-root> --project project.json` to try application changes. An editable checkout records a development producer and bypasses persistent stage cache, even when clean. Keep source unchanged during a command.

## Fast edit loop

- `uv run --locked ruff format`
- `uv run --locked ruff check --fix`
- `uv check --locked`
- `uv run --locked pytest -q <changed-contract-tests> <relevant-workflow-tests>`

## Contract conformance

Run the pure foundations, schema validators, artifact boundaries, and independent consumer together:

```bash
uv run --locked pytest -q tests/jbt/domain tests/jbt/contracts tests/jbt/artifacts tests/integration/conformance
```

These tests also run in the ordinary pytest suite.

The [contract dependencies](./contract-dependencies.md) include native libraries for real Parquet, SQL/UDF, and Beancount checks. Dependency provisioning and advisory checks may access the network; the financial tests must not fetch files, install extensions, or contact services.

## Full quality gate

- `uv run --locked ruff format --check && uv run --locked ruff check && uv check --locked && uv run --locked tq check && uv run --locked pytest -q`

Run this combined check before opening or updating a pull request. For changes to packaging or installed entry points, also follow the [wheel smoke test](../standards/releases.md#build-and-smoke-test-the-release).

## Pre-commit hooks

Install `pre-commit` and `commit-msg` hooks through one command:

- `uv run --locked prek install`

The default hook set covers hygiene checks, Markdown spelling, lockfile updates, Ruff formatting and linting, secret scanning, commit message policy, type checking, and Bandit.

Run all hooks locally with `uv run --locked prek run -a`.

Run spelling alone with `uv run --locked prek run cspell --all-files`, or use `--files <changed Markdown paths>` for a focused edit. The hook checks tracked Markdown, including future documentation pages. Correct prose rather than adding dictionary exceptions; add reviewed project terms to `cspell.json` only for genuine terminology. The VS Code Code Spell Checker extension can use the same config for immediate feedback, but is optional.

When rotating external hook revisions, use a frozen update flow so `.pre-commit-config.yaml` stays SHA pinned. See [Pin maintenance](./pin-maintenance.md).

## Security and dependency audit

- `uv run --locked bandit --configfile pyproject.toml -r src`
- `uv audit --locked`

These commands are also enforced in CI. `uv audit` checks all groups and extras in the locked resolution, including dependencies that are not installed on the current platform. In addition, `tool.uv.audit.malware-check` makes every uv sync query OSV for known malware in the locked resolution and stop before installing a match. This check relies on published advisories, so it complements rather than replaces dependency review.

The project opts into the released but unstable `uv check`, `uv audit`, and malware-check interfaces through `tool.uv.preview-features`; remove each feature name after Astral declares that feature stable.
