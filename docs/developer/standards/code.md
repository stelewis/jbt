# Code Standards

Architecture, boundary, and structural standards for `jbt`.

## Architecture

- **Composition root:** construct the object graph in one place (CLI entrypoint / app bootstrap) and inject dependencies explicitly via constructors or factories—never via global state or hidden defaults inside domain logic.
- **One-way inward layering:** interfaces, CLI, and adapters depend on domain modules; domain modules stay pure (no IO, filesystem, env vars, subprocesses, VCS, or external SDKs). Requests flow inward; authoritative decisions and derived data flow outward.
- **Thin orchestration:** workflows coordinate boundary calls and domain operations; business rules and validation live in domain units.
- **Strict boundaries:** adapters convert formats without guessing intent or silently coercing. Reject invalid inputs with actionable location details.
- **Narrow interfaces:** depend on small protocols/ABCs modelling only what the consumer needs.

## Security Edges

- **Fail closed at boundaries:** validate CLI, config, filesystem, archive, and environment input before use.
- **Constrain filesystem and subprocess access:** keep both at the edges, defend against `..`, symlink, absolute-path, and root-escape traversal, and pass explicit `argv` arrays with validated inputs to subprocesses.
- **Safe diagnostics:** make logs and errors actionable without leaking secrets or sensitive data.

## Structural Rules

- **Strong internal types:** use dedicated types for identifiers and closed vocabularies instead of stringly-typed values drifting through core logic.
- **Explicit defaults:** keep missing/invalid-field defaults out of function signatures and runtime models; place defaults in the composition root or boundary config.
- **Structured errors:** use a closed set of named exception or result types with structured context across module boundaries; never swallow errors with catch-all handlers or sentinel returns.
- **Exact module imports:** import from owning modules rather than package `__init__.py` re-export hubs.
