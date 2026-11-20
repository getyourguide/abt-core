# abt-git-tools

Granular LangChain `@tool` functions for local **git** operations in [abt](https://github.com/getyourguide/abt-core) agents.

**Shorthand:** `git` · **Package id:** `abt-git-tools`

For GitHub CLI (`gh`) tools — PRs, issues, Actions, releases — install **[abt-gh-tools](../abt-gh-tools/)** (`gh` shorthand).

```bash
abt docs package git --project-root .   # full component → tool catalog
```

## Why

Clone once under `/workspace/repos/`, then run focused read or write git tools with minimal schema overhead. Pair with **abt-gh-tools** when agents need GitHub API/CLI data.

## Components

| Component | Access | Tools |
|-----------|--------|-------|
| **clone** | read | `git_clone` |
| **workspace** | read | `git_repo_search`, `git_file_read`, `git_log`, `git_diff`, `git_show`, `git_dir_list`, `git_deepen` |
| **write** | write | `git_push`, `git_commit`, `git_create_branch`, `git_file_write`, `git_file_content_write`, `git_file_edit`, `git_lfs_pull` |

Cloned repos are untrusted: paths are resolved through symlinks and must stay inside the clone, and `.git` is never written. See [Cloned repos are untrusted](../../docs/reference/git-tools.md#cloned-repos-are-untrusted).

Write tools are gated at **compile time** via `config.packages.abt-git-tools` (default `allow_writes: false`).

## Tool spec syntax

Individual tools or package wildcards (`git__<tool>` or `git__*`, double underscore):

```yaml
tools:
  - git__git_clone
  - git__git_log
  - git__*                    # all enabled read tools (+ writes when allow_writes permits)
  - git__git_file_write          # write — needs allow_writes
```

Unknown specs (e.g. `git__read`, `git__investigation`) fail at compile time because the tool does not exist.

## Installation

```yaml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-git-tools
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-gh-tools   # usually needed alongside git
```

```bash
abt deps
```

## Usage

```
git_clone("acme/data-pipelines")      # via git__git_clone spec
git_repo_search("acme___data-pipelines", "connection_id", "dags/")
git_log("acme___data-pipelines", max_entries=20, author="alice")
```

For `run_view`, `pr_list`, etc. see [abt-gh-tools README](../abt-gh-tools/README.md).

## Full docs

See [docs/reference/git-tools.md](../../docs/reference/git-tools.md) and [docs/reference/gh-tools.md](../../docs/reference/gh-tools.md).
