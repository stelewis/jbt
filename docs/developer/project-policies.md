# Project Policies

Project policies enforced by automation.

## GitHub Actions policy

Repository workflows do not use `pull_request_target`, `workflow_run`, or `issue_comment` to execute CI against pull requests. Pull-request validation stays on the unprivileged `pull_request` trigger, and workflows that need issue mutation keep that write scope isolated from checkout and upstream inspection steps.

### External actions must be SHA pinned

Policy file: `.github/workflows/pinned-actions-policy.yml`

All external `uses:` references in workflows and composite actions must pin to a full 40-character commit SHA.

Allowed exceptions:

- local actions (`./...`)
- `docker://` references

Why this matters:

- protects workflows from mutable tag drift
- keeps CI reproducible and auditable
- reduces supply-chain risk

## Pre-commit hook policy

### External pre-commit hooks must be frozen to SHAs

Policy file: `.github/workflows/frozen-pre-commit-policy.yml`

All external pre-commit hooks in `.pre-commit-config.yaml` must pin `rev:` to a full 40-character commit SHA.

Allowed exceptions:

- local hooks (`repo: local`)

Why this matters:

- protects local quality and secret-scanning automation from mutable tag drift
- keeps hook execution reproducible across contributor machines and CI
- aligns hook trust with the same supply-chain bar as GitHub Actions

## Dependency updates

[Dependabot](../../.github/dependabot.yml) covers Python dependencies, pre-commit hooks and GitHub Actions in both workflows and local composite actions. The [Beancount build review](./tools/pin-maintenance.md#beancount-build-tools) covers isolated build dependencies outside the project audit.

## Security disclosure policy

Potential vulnerabilities must be reported privately using the process in `SECURITY.md`.
