# Local Workflows

Core contributor commands for day-to-day work.

## Environment setup

- `uv sync --locked --python 3.15`
- `uv run --locked prek install`

Use uv 0.14.0 or later to install the reviewed `uv.lock` without re-resolving dependencies. Supported Python is 3.15 or later. To update an existing uv-managed 3.15 installation to the latest patch available to uv, run `uv python upgrade 3.15` before syncing.

Use the [quickstart](../../user/quickstart.md) with `uv run --locked jbt` to try application changes in a fresh synthetic record. Keep source unchanged during a command.

## Fast edit loop

- `uv run --locked ruff format`
- `uv run --locked ruff check --fix`
- `uv check --locked`
- `uv run --locked pytest -q <changed-tests>`

## Full quality gate

- `uv run --locked ruff format --check && uv run --locked ruff check && uv check --locked && uv run --locked pytest -q`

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

The project opts into type checking, auditing, malware checks and build dependency hashes through `tool.uv.preview-features`. Remove each feature name when Astral declares it stable.

## Updating Python dependencies

Run `uv lock --upgrade`, review the lockfile diff, then run `uv audit --locked` and the full quality gate. The lock upgrade does not refresh exact build constraints, and the project audit does not cover packages used only in isolated builds.

When changing Python versions, compare `uv sync --locked --no-cache --no-build --reinstall --dry-run --python <version>` on the old and proposed interpreters for each target platform. Investigate any new source build before adopting the interpreter, even if the tests pass.

Beancount needs a source build on Python 3.15. Keep its build tools in `tool.uv.build-constraint-dependencies`, not the development environment. When refreshing them, check Beancount's build requirements and Meson's conditional dependencies, then regenerate candidate versions and hashes:

```bash
printf '%s\n' bison-bin flex-bin meson meson-python ninja patchelf winflexbison-bin |
    uv pip compile --upgrade --python-version 3.15 --universal --generate-hashes -
```

Review the complete resolution, including transitive tools, against published advisories. Update the requirements and hashes together, run `uv lock`, then run `uv sync --locked --no-cache --reinstall-package beancount` and the [wheel smoke test](../standards/releases.md#build-and-smoke-test-the-release). A cached wheel can hide a missing build hash.
