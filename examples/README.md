# Examples

Self-contained abt projects. Each has an `abt.yaml`, a `profiles.yaml.example` and its own README.

| Example | Shows | Needs for a live run |
|---|---|---|
| [`hello-world`](hello-world) | One agent and a test suite | `ANTHROPIC_API_KEY` |
| [`slack-workflow`](slack-workflow) | A Slack trigger (dormant), a thread source, a summarizer agent and a Slack exposure | `ANTHROPIC_API_KEY` (Slack only for real delivery) |
| [`jira-workflow`](jira-workflow) | A Jira trigger (dormant), an issue source, a triage agent and a Jira comment plus transition exposure | `ANTHROPIC_API_KEY` (Atlassian only for real delivery) |
| [`test-judges`](test-judges) | Exact checks and the `says` and `golden` LLM judges | `ANTHROPIC_API_KEY` |

## Before you start

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/). Clone the repository and install abt from it:

```bash
git clone https://github.com/getyourguide/abt-core.git && cd abt-core
uv venv --python 3.13 && source .venv/bin/activate
uv pip install ".[all]"
```

## Run an example

```bash
cd examples/hello-world
abt compile                                 # no model call
abt list                                    # no model call
abt test --dry-run                          # no model call

cp profiles.yaml.example profiles.yaml      # gitignored; reads credentials from environment variables
export ANTHROPIC_API_KEY=...
abt test                                    # live: calls the model
```

`compile`, `list`, `graph`, `docs generate` and `test --dry-run` never call a model and work before
you create a `profiles.yaml`.

Workflows read their inputs from sources and deliver results through exposures. Both have
safe switches, so the workflow examples run end to end without Slack or Jira:

```bash
abt dispatch -s <workflow> --mock-sources '{<source>: "text"}' --skip-exposures
```

Without `--mock-sources` the source is fetched for real, and without `--skip-exposures` the result
is posted. Both need the service credentials in `profiles.yaml`.
