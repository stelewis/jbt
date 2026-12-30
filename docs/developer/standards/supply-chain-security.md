# Supply-Chain Security

The default posture is strict: prefer less code, fewer dependencies, fewer permissions, and fewer automation surfaces.

## Threat model

Protect financial records, credentials, and the integrity of published distributions. A compromised dependency or build tool can run code with the caller's permissions, read private data, or alter a distribution before publication. A development tool can do this even if users never install it.

The threat model includes:

- Untrusted inputs e.g., CLI arguments, configuration, environment variables, third-party content fetched from the web or external APIs.
- Supply-chain surfaces e.g., dependencies, GitHub Actions, hooks, build tools, release tooling, and any AI-agent skills, prompts, or MCP servers.
- Vulnerabilities that enable unintended code execution, privilege escalation, secret exposure, path traversal, tampering, or trust expansion.

Untrusted text can also influence a privileged tool. For example, an issue or dependency README can contain prompt injection that directs an agent to download and run unverified code or disclose a token. Treat that content as data, not authorization. See [Security Standards](./security.md) for input, path, and automation boundaries.

## Layers of protection

| Layer | Responsibility |
| --- | --- |
| Human judgment | Decide whether the added code and permissions are justified. |
| Repository checks | Audit the full locked Python resolution and check code and commits. |
| GitHub intelligence | Highlight dependency changes, available updates, and known risks. |
| Branch and release protection | Control what can merge and who can publish the tested artifacts. |

## Evaluating new additions

Apply the same scrutiny to dependencies, GitHub Actions, hooks, build and release tools, and agent integrations such as skills, prompts, and MCP servers.

For a new or materially changed trust relationship, explain in the pull request:

- **Need:** What problem justifies the addition? Prefer existing tools or a small amount of clear local code over a marginal dependency.
- **Provenance:** Who maintains it? What do its adoption, maintenance history, release practices, and support tell us? Prefer well-maintained tools with clear ownership and a long track record, and first-party or widely trusted Actions.
- **Scope:** Which indirect dependencies, install scripts, binaries, and license obligations come with it? What access does it need to files, the network, tokens, or the repository?
- **Maintenance and validation:** How will we keep it updated, and what did we check?

Reject additions with a weak trust case. Prefer mainstream, well-maintained tools with clear ownership and a long track record. Prefer first-party or widely trusted GitHub Actions. Reject low-trust, low-rigor, or weakly maintained packages and actions by default. Remove unused dependencies, workflows, hooks, and credentials promptly.

## Repository checks

- Keep dependency changes reviewable in the lockfile. Pin external Actions and hooks to immutable revisions. A pin fixes which code runs, not whether it is safe.
- Before syncing, uv checks the locked resolution for known malware. CI runs `uv audit --locked` against the full Python resolution, including unchanged packages. A newly published advisory can therefore fail an unrelated pull request.
- Require hashes for dependencies uv downloads into isolated builds. Beancount has no Python 3.15 wheel, so disabling source builds would block clean installs. [Review its build tools separately](../tools/local-workflows.md#updating-python-dependencies). This control does not verify system tools, previously built wheels or the `uv_build` backend bundled with uv.
- Betterleaks scans staged changes before commit and repository history in CI. Bandit checks Python code in local hooks and CI.

## GitHub highlights changes and known risks

For a manifest or lockfile change, GitHub's [built-in dependency review](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/reviewing-dependency-changes-in-a-pull-request) in **Files changed** can help explain the diff. It compares dependencies GitHub recognizes and highlights known vulnerabilities in added or updated versions.

- Dependabot proposes updates for Python dependencies, pre-commit hooks, and Actions used in workflows and local composite actions.
- GitHub's default CodeQL setup scans Python and GitHub Actions workflows with the default query suite.
- GitHub secret scanning and push protection are enabled to complement local and CI scans.

## Branch and release controls govern merging and publication

Require MFA for privileged maintainers. Protect `main` and release branches with required review and status checks. Keep repository access and workflow permissions minimal and explicit.

Separate building from publishing. Only the publication job receives permission to request the identity token for PyPI. It publishes the tested distributions without rebuilding them. See [Release Standards](./releases.md) for the source and artifact checks.

## Exceptions

Keep exceptions rare. Document the accepted risk, compensating controls, and exit path in the pull request. Record durable changes to trust or automation policy in an ADR as well.
