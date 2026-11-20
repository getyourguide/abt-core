# Adapters

Optional **source providers** and **exposure dispatchers** shipped with abt-core live here (`slack/`, `jira/`, `confluence/`, `local/`, `email/`). They are registered in `pyproject.toml` under `abt.source_providers` and `abt.exposure_dispatchers`.

| Adapter | Type | Requires extra |
|---------|------|----------------|
| `slack` | source + exposure | `abt-core[slack]` |
| `jira` | source + exposure | `abt-core[jira]` |
| `confluence` | exposure | `abt-core[confluence]` |
| `local` | exposure | *(none — stdlib only)* |
| `email` | exposure | *(none — stdlib only)* |
