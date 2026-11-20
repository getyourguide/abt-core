# Templates

A companion path to the [Quickstart](../getting-started/quickstart.md), not a separate
track: each template creates a project from scratch with `abt init`, walks you through
the generated files, runs it, then adds a feature or two. You learn by doing, not by
reading a file listing.

**Prerequisites:** [Installation](../getting-started/installation.md) done, `abt` in your PATH.

| Tutorial | Template | Features covered | Time |
|----------|----------|-----------------|------|
| [Hello World](hello-world.md) | `basic` | Agent anatomy, prompts, test, doctor | ~5 min |
| [Content Review Workflow](content-review.md) | `intermediate` | Delegation, contracts, tools, context, transformers | ~15 min |
| [Incident Response](incident-workflow.md) | `advanced` | Workflow order, sources/exposures, retrievers, CI | ~20 min |

Start with Hello World. Move to the next tutorial once you've outgrown the current one. Each tutorial ends with links to the relevant [Build](../build/index.md) reference pages.

!!! tip "Which template should I start with?"
    Start with `basic` if you're new to abt. Move to `intermediate` once you need multi-agent delegation, Pydantic contracts, or transformers. Use `advanced` when you need live Slack/Jira/Confluence integrations.
