---
name: Python
description: Python source conventions for clear APIs, documentation, and imports.
applyTo: "**/*.py"
---

- Prefer clear names and types over comments; document only non-obvious contracts, side effects, invariants, units, and failure modes without restating signatures, types, or visible control flow.
- Keep necessary docstrings concise, Google-style, and wrapped to 72 characters.
- Use modern annotation syntax supported by the project's minimum Python version.
- Use keyword-only parameters when they improve call-site clarity.
- Import symbols from their owning modules rather than package re-export hubs.
