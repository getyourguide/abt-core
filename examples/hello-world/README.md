# hello-world

One agent (`agents/hello.md`) and a test suite (`tests/hello.yaml`).

## Run

```bash
cp profiles.yaml.example profiles.yaml
export ANTHROPIC_API_KEY=...

abt compile
abt list
abt test --dry-run       # prints the plan, no model call
abt run -s hello -p "Say hello to the world."
abt test                 # live: runs the agent, then the checks
```

`abt compile` prints:

```text
  Manifest ready (1 agents).
Compiled 1 agent(s).
```

`abt list` prints `hello`. `abt test --dry-run` prints the plan, which includes:

```text
● Test suites

  ✓ hello  cases=2
    · greets_the_world  checks: 1x not_contains, 1x python, 1x says  prompt_chars=23
    · greets_by_name  checks: 1x contains  prompt_chars=10
```

A live `abt test` prints `2 of 2 tests passed`.
