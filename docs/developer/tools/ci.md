# CI And Automation

CI and project automation contracts that contributors should keep in sync with local commands.

## CI jobs

The CI workflow enforces:

- commit message policy through Commitizen
- project hygiene checks through selected `prek` hooks
- Markdown spelling through the pinned CSpell hook
- formatting and lint through Ruff
- type checking through `uv check` and Ty
- the ordinary pytest suite, including contract conformance, on Linux
- security checks through Betterleaks, Bandit, and `uv audit`

## Workflow shape

The [CI workflow](../../../.github/workflows/ci.yml) runs on pushes and pull requests to `main`, and through manual dispatch. Its test job runs on Linux with a twenty-minute timeout. Superseded CI runs are cancelled.

Checkout steps in repository workflows set `persist-credentials: false` unless a later step actually needs authenticated Git operations. That keeps the runner from leaving `GITHUB_TOKEN` material in the checked-out repository config when jobs execute untrusted branch contents during normal pull-request CI.

The `.github/workflows/copilot-setup-steps.yml` workflow prebuilds the GitHub Copilot coding-agent environment. It reruns automatically when the workflow itself, the shared `.github/actions/setup-python-uv` action, or locked Python dependency manifests change, so the Copilot environment contract is validated alongside CI dependency changes.

CI, publication builds, and the Copilot environment share [Python/uv setup](../../../.github/actions/setup-python-uv/action.yml). The action selects the newest uv release satisfying `tool.uv.required-version`, then selects Python and installs locked dependencies with `uv sync --locked --python "$PYTHON_VERSION"`. uv can use an existing interpreter or provision one. Dependabot maintains the action pin, not the uv feature floor; `uv run --locked` checks lockfile consistency before executing.

The local type-check hook runs the same `uv check --locked` command as CI. It uses the project's locked Ty version rather than a separate hook environment with its own uv pin.

CI tests platform behavior in the locked checkout. The [publication workflow](../standards/releases.md#build-and-smoke-test-the-release) owns packaging and installation checks against the artifacts it will publish.

## Dependency automation

Dependabot is configured for three update surfaces:

- GitHub Actions workflows and local composite actions
- pre-commit hook revisions
- Python dependencies managed through `uv`

All Dependabot commit messages use the `chore(scope)` convention so commit policy checks continue to pass.

External `uses:` refs are pinned to full commit SHAs with inline version comments so Dependabot can update them cleanly. External pre-commit hooks are frozen to SHAs with `# frozen:` comments.

## Secret scanning

The commit hook scans staged additions. CI fetches full history and runs `uv run --locked prek run betterleaks-history --hook-stage manual`. Betterleaks scans the checked-out commit and its ancestors, including merge patches. On a pull request this covers the proposed merge. Commits reachable only from other branches, tags or local checkpoints are out of scope. Use a full clone for the same history coverage locally.

Both hooks explicitly load `.betterleaks.toml` and redact findings. The configuration filters frozen hook pin lines and two exact synthetic accession digests in the cash example, not arbitrary example data or identifiers.

## Contributor expectation

If you change local commands, hooks, or dependency surfaces, update CI and these docs in the same change.
