# abt-gh-tools

GitHub CLI (`gh`) tools for abt agents. Operates on repos cloned via **abt-git-tools** (`git__git_clone`).

**Shorthand:** `gh` · **Package id:** `abt-gh-tools`

## Components

| Component | Access | Tools |
|-----------|-------|-------|
| **pull_requests** | read + write | `gh_pr_list`, `gh_pr_view`, `gh_pr_diff`, `gh_pr_checks`, `gh_pr_create`, `gh_pr_update`, `gh_pr_review`, `gh_pr_merge` |
| **issues** | read + write | `gh_issue_list`, `gh_issue_view`, `gh_issue_update` |
| **comments** | write | `gh_comment` |
| **actions** | read | `gh_run_list`, `gh_run_view` |
| **releases** | read | `gh_release_list` |

Write tools are gated at **compile time** via `config.packages.abt-gh-tools` (default `allow_writes: false`).

## Agent specs

Individual tools or package wildcards:

```yaml
tools:
  - git__git_clone                # clone first (abt-git-tools)
  - gh__gh_run_view              # shorthand__tool — single tool
  - gh__*                     # all enabled read tools (+ writes when allow_writes permits)
  - gh__gh_pr_merge              # write — needs allow_writes
```

Invalid specs (unknown tools) fail at compile time — e.g. `gh__read`, `gh__pull_requests`, or a bare `gh_pr_merge` without the `gh__` prefix.

## Install

```yaml
# abt_packages.yml
packages:
  - local: ../../packages/abt-gh-tools
```

Or from git:

```yaml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-gh-tools
```

## Config

```yaml
config:
  packages:
    abt-gh-tools:
      allow_writes: false
      components:
        pull_requests:
          allow_writes: true
```

See [gh-tools.md](../../docs/reference/gh-tools.md) and [packages.md](../../docs/reference/packages.md).
