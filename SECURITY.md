# Security Policy

## Supported Versions

abt-core is pre-1.0 (see [CONTRIBUTING.md](CONTRIBUTING.md#stability-policy)).
Only the latest released minor version receives security fixes.

| Version | Supported          |
|---------|--------------------|
| 0.0.x   | Yes                |

## Reporting a Vulnerability

If you discover a security vulnerability in abt-core, please report it
responsibly:

1. **Do not** open a public GitHub issue.
2. Report it privately through **Security → Report a vulnerability** on this repository (GitHub private vulnerability reporting). Include:
   - A description of the vulnerability.
   - Steps to reproduce.
   - Potential impact.
3. You will receive an acknowledgment within 48 hours.
4. A fix will be developed privately and released as a patch.

## Scope

abt-core handles LLM credentials, API keys, and potentially sensitive prompt
content. Security concerns include but are not limited to:

- Credential leakage through logs, artifacts, or manifests.
- Prompt injection via user-controlled inputs (sources, templates).
- Arbitrary code execution through plugin loading or Jinja templates.
- Path traversal in project file resolution.

A project directory is executable configuration, not data: `mcps/*.json` can start processes
and send environment variables to a URL, `tools/*.py`, `providers/*.py` and `handlers/` are
imported, and `abt.yaml` can turn on `live_compile`, which connects MCP sources during
`abt compile`. Compiling, running, documenting, listing (`abt list`) or checking (`abt doctor`) a
repository you do not trust is therefore equivalent to running its code, because each of those
commands imports `tools/`, `providers/` and `handlers/`; review it first or use a throwaway
environment. The `python` check expression in a test's `checks:` is not a sandbox either: it runs
with full interpreter access, inside the same trust boundary.

## Pull Requests From Forks

CI runs for pull requests from forks on GitHub-hosted runners. Those runs get a read-only token
and no repository secrets, and GitHub requires a maintainer's approval before a first-time
contributor's workflows start. Review a fork's workflow changes before approving the run.
