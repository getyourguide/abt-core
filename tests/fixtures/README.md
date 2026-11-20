# Fixture projects

abt projects the tests compile and run. Nothing here calls a real service; the live tests are opt-in and skip by default.
Runnable demos for people live in [`examples/`](../../examples).

| Project | Used for |
|---|---|
| `stress_project` | Broad compile, list, doctor, dry-run and CLI coverage: agents with sources, retrievers, transformers, contracts, middleware, handlers, approvals and tests |
| `workflow_project` | Workflow dispatch: conditional edges and per-branch exposures, subagents (sync and async) on workflow nodes, `abt chat` over a multi-source workflow, a local-file approval provider |
| `selector_project` | `-s` selectors (`+`, `tag:`, closures) and lazy external context |

`stress_project` needs a `profiles.yaml` next to it for tests that resolve a profile. CI copies `profiles.yaml.example`;
locally do the same: `cp tests/fixtures/stress_project/profiles.yaml.example tests/fixtures/stress_project/profiles.yaml`.

Run the broader scripts with `uv run python tests/fixtures/stress_project/sdk_smoke.py` and `heavy_smoke.py`.
