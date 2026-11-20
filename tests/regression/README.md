# Behavioural regression harness

## What it does

`compare_against_main.sh` runs a fixed matrix of real `abt` CLI commands against
`tests/fixtures/workflow_project` twice — once on a base ref (`origin/main` by default) and once on the current
branch — and diffs what each run actually leaves behind in `target/manifest.json`: the agent
count, the sorted list of workflow names, and the count of agents with a non-empty
`system_prompt`. If those facts differ between the two revisions, the script prints a diff and
exits non-zero.

## Why it exists

No unit test asserts what is actually *inside* a written manifest, so a green suite can hide changes to it.
The harness guards these written-artifact invariants:

- `abt compile -s <agent>` must keep every workflow in the written manifest.
- `abt dispatch -s <workflow>` must not shrink the shared `target/manifest.json` down to the dispatched
  workflow's closure. `abt publish` and `abt docs serve` read that artifact without recompiling.

The script diffs each command's artifacts against a base ref, so these checks are repeatable.

## How to run it

```bash
bash tests/regression/compare_against_main.sh                       # tests/fixtures/workflow_project vs origin/main
bash tests/regression/compare_against_main.sh tests/fixtures/stress_project
bash tests/regression/compare_against_main.sh tests/fixtures/workflow_project some-other-ref
```

It requires a clean working tree (`git status --porcelain` empty) because it checks out other
git revisions in place and switches back when it's done, including on failure. It temporarily
writes `<project>/profiles.yaml` from `profiles.yaml.example` if the project doesn't already
have one (needed for `abt dispatch` to get past profile resolution at all) and removes it
again on exit — it is gitignored and is never committed. It also removes `<project>/target`
before every command and again at the end, so a clean run leaves `git status --short` empty.

## Reading the result

- **No diff, exit 0**: the two revisions agree on what ends up in `target/manifest.json` for
  every command in the matrix.
- **A diff, exit non-zero**: something about the written manifest differs between the base ref
  and the current branch. That is either:
  - a **regression** — an unintended change to what gets written, the exact class of bug this
    harness exists to catch, or
  - a **deliberate change** that is part of the PR under review (e.g. a documented, temporary
    behavioural change called out in a commit message).

  Either way, do not edit this script to make the diff disappear. A deliberate change belongs
  in the PR description with the diff as evidence; a regression needs a fix.

## Known expected divergences

- Any command that writes a manifest from a selective compile (`compile -s <agent>`,
  `doctor -s <agent>`, ...): `target/manifest.json` contains every agent
  regardless of the selector (out-of-scope agents carry `compiled: false` and empty
  rendered prompts). Comparing against a `main` from before that change shows a larger
  agent count on these rows, while the non-empty-`system_prompt` count still reflects only
  the selector's closure — that count, not the agent count, is what a selector narrows.

## Why it is not part of the normal test suite

This script checks out `origin/main` and other revisions in place, mid-run, on the real
working tree. That is fundamentally incompatible with `uv run pytest` (which must never mutate
git state as a side effect of collecting/running tests) and with running any test in
parallel with other git operations. It is a standalone script, run by hand or as a dedicated
CI step — never imported or collected by pytest.
