# Pin Maintenance

Dependabot proposes updates for GitHub Actions and pre-commit hooks. Before merging an update or rotating a pin manually, review the upstream release notes and confirm the proposed commit belongs to that release. Apply the [supply-chain review criteria](../standards/supply-chain-security.md#evaluating-new-additions) if the change introduces new code sources or permissions.

## GitHub Actions

Update the full commit SHA and release comment together in workflows and composite actions. For annotated tags, use the commit the tag points to, not the tag object.

```yaml
uses: owner/repo@0123456789abcdef0123456789abcdef01234567 # v1.2.3
```

When adding a composite action, check that its directory is covered by [Dependabot](../../../.github/dependabot.yml).

## Pre-commit hooks

Run `uv run --locked prek update --freeze` for manual updates. Review the changed revisions and run `uv run --locked prek run -a`. Keep the generated comment so reviewers can identify the release:

```yaml
rev: 0123456789abcdef0123456789abcdef01234567  # frozen: v1.2.3
```

## Beancount build tools

The [weekly build review](../../../.github/workflows/beancount-build.yml) audits the constrained build tools, checks for updates and reports compatible Beancount wheels. Scheduled runs maintain one issue. Manual runs only report findings.

To reproduce the review without installing project dependencies:

```bash
uv lock --check
uv run --no-project python .github/scripts/review_beancount.py
```

Findings go to standard output and audit details to standard error. A failed lookup is not a clear report. For build-tool updates, [refresh the constraints and verify a clean build](./local-workflows.md#updating-python-dependencies).
