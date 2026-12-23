# Release Standards

Publish each version once from one selected source commit, validate the built distributions, and publish those same bytes. The published package name/version is the canonical production producer identity; the source commit is provenance. Version and contract classification belong to [Versioning](../versioning.md); this page owns the distribution and publication workflow.

## Select the release source

Land the version, changelog, and affected contract documentation on `main` through the normal reviewed workflow. Run the [wheel smoke test](#build-and-smoke-test-the-release) from a clean checkout of the intended release commit before creating its annotated `v<project-version>` tag and publishing the immutable GitHub release. This catches packaging failures while the intended version can still be corrected. Publication repeats the check against the actual artifacts it will upload.

The [publication workflow](../../../.github/workflows/publish.yml) checks out that revision and provisions the locked development environment through the [shared setup action](../../../.github/actions/setup-python-uv/action.yml). Before quality checks or distribution builds, it queries the triggering release ID through the REST API. The gate requires the expected ID and tag, published state, explicit boolean immutability, and agreement with the checked-out project's version. The repository setting applies only to future releases; neither it nor the webhook proves this release's immutability or version agreement. GitHub locks the published tag and prevents reuse of its name, including after release deletion.

Different code requires a new version. Publication runs for a tag are serialized and PyPI duplicate-file rejection is not skipped. GitHub immutability protects its tag and assets, not a separate package index; the fixed wheel/source filenames and failing duplicate upload preserve the once-only PyPI publication path. A partially failed upload requires release-process review, not a rebuild, silently skipped files, or another producer under that version.

The checked-out commit is the release source. Neither uncommitted files nor a later branch tip belongs in that release. Provisioning may access package or advisory services; it is separate from financial processing.

## Build and smoke-test the release

The release build job runs the ordinary quality gates against the exact tagged checkout, then runs `uv build --no-sources`. This builds the source distribution and builds the wheel from it. The packaging backend owns archive construction; no separate archive comparison is needed.

The installed smoke test provisions that wheel and a synthetic external importer in an isolated `uv tool` environment. Authoring, building and replaying one record outside the checkout prove the console entry point, packaged resources, built-in and external importer discovery, and the wheel's release identity. Ordinary tests own detailed financial expectations, deterministic publication, and recovery failures. The importer interface remains [experimental pending interpreter qualification](../../plans/delivery.md#interpreter-qualification-separate-release-readiness-gate).

To check packaging locally, build from the intended checkout into an empty output directory and test its wheel:

```bash
uv build --no-sources --out-dir dist
uv run --locked pytest -q -m e2e --release-wheel dist/*.whl
```

Local builds include uncommitted edits. The smoke test does not change your tool installation or publish anything. Provisioning may contact package indexes and advisory services.

## Publish the tested artifacts

After validation, the build job uploads `dist/`. The dependent publication job downloads that artifact and publishes it to PyPI without rebuilding. It uses the protected PyPI publication environment and narrowly scoped identity-token permission for trusted publishing; build and checkout need only repository read access. Do not regenerate distributions between validation and publication.

## Release availability

Preserve published releases where practical: historical verification depends on obtaining the recorded version in a supported environment. Report unavailable or unsupported releases honestly. Exact historical dependencies or runnable archives require a separately justified design, not an implicit extension of publication.
