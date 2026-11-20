# Guides

Task-oriented walkthroughs. Each assumes you finished [Getting started](../getting-started/index.md).

## Path to production

Work through these in order; skip a step you do not need yet.

1. [Your first workflow](your-first-workflow.md): one source, agent and exposure running end to end.
2. [Project flags](project-flags.md) and [Middleware](middleware.md): set run guardrails (timeouts, call limits, budgets) before real traffic.
3. [Structured outputs](structured-outputs.md): make output machine-checkable where downstream code reads it.
4. [Testing](../build/testing.md): YAML suites with a judge model, to gate changes.
5. [CI/CD with abt](ci-cd.md): compile, test and lint on every pull request.
6. [Observability](observability.md): metrics and OTLP traces in your collector.
7. [Stateless runs](stateless-runs.md): concurrent invocations from a service or container.
8. [Event-driven agents (Watch)](watch.md) and [Deploying to Kubernetes](deploying-to-kubernetes.md): trigger workflows from events and run the workers on a cluster.

Optional: [Publishing manifests](publish.md) to share public agents with other projects.

## Core

| Guide | Level | Time | What you build |
|-------|-------|------|----------------|
| [Your first workflow](your-first-workflow.md) | Beginner | ~15 min | Source → prompt → agent → exposure (Slack-style) |
| [RAG agent](rag-agent.md) | Intermediate | ~20 min | Agent with retrievers |
| [Multi-agent dependencies](multi-agent-workflows.md) | Intermediate | ~20 min | `subagents:` delegation, `workflows/` order/branching |
| [Slack integration](slack-integration.md) | Intermediate | ~15 min | Thread in, reply out |
| [Structured outputs](structured-outputs.md) | Intermediate | ~10 min | `output_schema` + contracts |
| [CI/CD with abt](ci-cd.md) | Intermediate | ~10 min | Compile, test and lint in CI |
| [Observability](observability.md) | Intermediate | ~15 min | Metrics, OTLP, Braintrust (optional extras) |
| [Stateless runs](stateless-runs.md) | Intermediate | ~10 min | Concurrent service / container invocations |
| [Project flags](project-flags.md) | Intermediate | ~5 min | dbt-style `flags:` in `abt.yaml` |
| [Using the Python SDK](using-the-sdk.md) | Intermediate | ~15 min | `AbtRunner` from code |
| [Loop detection](loop-detection.md) | Intermediate | ~10 min | Pattern-based stuck-loop detection |
| [Retries](retries.md) | Intermediate | ~5 min | Retry policies and backoff |
| [Middleware](middleware.md) | Intermediate | ~10 min | Declarative per-agent middleware stacks |
| [Rubric middleware](rubric-middleware.md) | Advanced | ~10 min | LLM-graded progress evaluation |
| [Cross-project composition (Loom)](loom.md) | Advanced | ~15 min | Share agents across team boundaries |
| [Event-driven agents (Watch)](watch.md) | Intermediate | ~30 min | Auto-dispatch entrypoint workflows from Slack, GitHub, Jira or cron |
| [Debugging a workflow (`abt chat`)](chat.md) | Intermediate | ~10 min | Interactive REPL: mock sources, re-run turns |
| [Publishing manifests](publish.md) | Intermediate | ~5 min | Push public agents for cross-project consumption |
| [Deploying to Kubernetes](deploying-to-kubernetes.md) | Advanced | ~15 min | `abt watch produce`/`abt watch consume` on k8s, replicas, health probes |

## Experimental

| Guide | Level | Time | What you build |
|-------|-------|------|----------------|
| [Context compaction](compaction.md) | Advanced | ~15 min | Long-run context window management |
| [Message collapse](collapse.md) | Advanced | ~10 min | Message merging heuristics |
| [Code interpreter](code-interpreter.md) | Advanced | ~10 min | Sandboxed JavaScript REPL tool |
| [Agent invoke API](watch.md#agent-invoke-api-consume-serve-api) | Advanced | ~15 min | HTTP invoke of public agents from `abt watch consume --serve-api` |

Experimental features may change in a minor release.

Deep dives live under [Build](../build/index.md). Starter projects: [Templates](../samples/index.md).
