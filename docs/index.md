# What is abt?

Build AI agents from Markdown and YAML files. An agent is a prompt plus a few lines of config. `abt` compiles those files into a dependency graph, then runs, tests and ships it. No framework code to wire by hand.

abt is for engineers who want agents they can review, test and version in git like any other code, and who need to change them without breaking what already works. It was built at GetYourGuide and runs in production there. It is alpha, so breaking changes can land in minor versions. Coming from dbt? See [Key concepts](getting-started/key-concepts.md).

## An agent is a file

```markdown title="agents/hello.md"
---
name: hello-agent # if no name is given, it inherits the file name
description: A minimal example agent.
model_id: anthropic:claude-haiku-5-5 # if not provided, goes to default in the profiles.yaml
---

You are a concise assistant. Answer in one word only.
```

Run it with a single command:

```bash
abt run -s hello-agent -p "what is the capital of France?"
```

Its test lives next to it, in `tests/hello.yaml`:

```yaml
agents:
  - agent: hello-agent
    tests:
      - name: answers_in_one_word
        prompt: "What is the capital of France?"
        matches: ['(?i)^paris[.!]?$']
```


- **One package** — prompts, tools, MCP servers, agents, human approvals and OpenTelemetry live in one project.
- **Richer systems, same files** — delegation, lifecycle handlers (`on_success`, `on_failure`) and recursion limits go in frontmatter, not code.
- **Testable** — tests live next to the agents and follow best software engineering practices.
- **Complex workflows created easily** — Connect sources (slack, github, jira,..) to custom prompts, agents, and much more.


## Get started

Installing, scaffolding a project and compiling it takes about a minute. Add an API key (or an AWS profile for Bedrock) and run your first agent right after.

[Install](getting-started/installation.md){ .md-button .md-button--primary }
[Quickstart](getting-started/quickstart.md){ .md-button }

| I want to | Start here |
|-----------|------------|
| See how the pieces fit, and what differs from dbt | [Key concepts](getting-started/key-concepts.md) |
| Start from a working project | [Templates](samples/index.md) |
| Write and tune agents | [Agents](build/agents.md) |
| Give an agent tools or MCP servers | [Tools](build/tools.md), [MCP](build/mcps.md) |
| Chain several agents | [Workflows](build/workflows.md) |
| Pull data in from Slack or Jira, and post results back | [Sources](build/sources.md), [Exposures](build/exposures.md) |
| Check that agents behave | [Testing](build/testing.md) |
| Find out whether a change made a workflow better or worse | [Benchmarks](build/benchmarks.md) |
| Follow a recipe | [Guides](guides/index.md) |
| Look up a flag or config key | [Reference](reference/index.md) |

## Project

[Contributing](project/contributing.md)
