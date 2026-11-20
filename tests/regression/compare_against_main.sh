#!/usr/bin/env bash
# Behavioural regression harness: runs a fixed matrix of `abt` commands against two git
# revisions of this repo (a base ref and the current branch) and diffs the facts each run
# leaves behind in <project>/target/manifest.json.
#
# Why this exists: no unit test asserts what is actually *inside* a written manifest.json.
# Two regressions (PR #278: dropped workflows on `abt compile -s`, and a shrunk shared
# manifest from `abt dispatch`) shipped through a green 7554-test suite and several review
# rounds and were only caught by manually diffing artifacts against origin/main. This script
# makes that manual act repeatable. See tests/regression/README.md for the full story.
#
# This is a standalone script, not a pytest module: it checks out other git revisions, which
# must never happen as a side effect of `uv run pytest`.
#
# Usage:
#   bash tests/regression/compare_against_main.sh [PROJECT_ROOT] [BASE_REF]
#
# PROJECT_ROOT defaults to tests/fixtures/workflow_project (relative to the repo root); BASE_REF defaults to
# origin/main. Exits 0 with no output when the two revisions agree, non-zero with a unified
# diff of the two report files otherwise.

set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

PROJECT_ROOT_ARG="${1:-tests/fixtures/workflow_project}"
BASE_REF="${2:-origin/main}"

# Resolve to a path relative to the repo root so it survives `git checkout` (which never
# touches files outside the tree it manages, but we still want one unambiguous value to
# pass to every `--project-root`).
PROJECT_ROOT="${PROJECT_ROOT_ARG%/}"

if [[ ! -d "$PROJECT_ROOT" ]]; then
  echo "ERROR: project root '$PROJECT_ROOT' does not exist (relative to repo root $REPO_ROOT)." >&2
  exit 1
fi

# --- Safety check: refuse to switch revisions with uncommitted work in the tree. ---
if [[ -n "$(git status --porcelain)" ]]; then
  echo "ERROR: working tree is not clean (git status --porcelain is non-empty)." >&2
  echo "This script checks out other git revisions and must not run over uncommitted work." >&2
  echo "Commit, stash, or discard your changes and re-run." >&2
  exit 1
fi

# --- Remember where we started so we can always get back, including on failure. ---
ORIGINAL_SHA="$(git rev-parse HEAD)"
ORIGINAL_BRANCH="$(git symbolic-ref --short -q HEAD || true)"

WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/abt-regression-harness.XXXXXX")"
BASE_REPORT="$WORKDIR/base.report"
HEAD_REPORT="$WORKDIR/head.report"
CMD_LOG="$WORKDIR/cmd.log"

# --- Fixture gap: tests/fixtures/workflow_project ships only profiles.yaml.example (gitignored real file is
# absent). `abt dispatch` needs a resolvable profiles.yaml before it reaches the compile step
# at all, so without one every revision fails identically at "No profiles.yaml found" *before*
# ever exercising the manifest-writing code path this harness exists to check. Untracked files
# survive `git checkout` of tracked paths, so writing this once up front covers both revisions.
# Never committed (profiles.yaml is gitignored); always removed again on exit. ---
PROFILES_PATH="$PROJECT_ROOT/profiles.yaml"
PROFILES_EXAMPLE="$PROJECT_ROOT/profiles.yaml.example"
CREATED_PROFILES_YAML=0
if [[ ! -f "$PROFILES_PATH" && -f "$PROFILES_EXAMPLE" ]]; then
  cp "$PROFILES_EXAMPLE" "$PROFILES_PATH"
  CREATED_PROFILES_YAML=1
fi

cleanup() {
  local exit_code=$?
  rm -rf "${PROJECT_ROOT:?}/target"
  if [[ "$CREATED_PROFILES_YAML" -eq 1 ]]; then
    rm -f "$PROFILES_PATH"
  fi
  if [[ -n "$ORIGINAL_BRANCH" ]]; then
    git checkout --quiet "$ORIGINAL_BRANCH"
  else
    git checkout --quiet "$ORIGINAL_SHA"
  fi
  rm -rf "$WORKDIR"
  exit "$exit_code"
}
trap cleanup EXIT

# --- Command matrix: each row is independent and preceded by a clean target/. ---
declare -a MATRIX=(
  "compile"
  "compile -s detect"
  "doctor"
  "doctor -s detect"
  "list"
)

# Pulls the facts that matter out of a manifest.json: agent count, sorted workflow names,
# and how many agents have a non-empty system_prompt. Kept out of the shell so workflow/agent
# ordering and JSON quirks don't leak into string-diffing logic.
extract_facts() {
  local manifest_path="$1"
  python3 - "$manifest_path" <<'PYEOF'
import json
import sys

with open(sys.argv[1], "rb") as fh:
    manifest = json.load(fh)

agents = manifest.get("agents", {})
workflows = sorted(manifest.get("workflows", {}).keys())
nonempty_prompts = sum(1 for a in agents.values() if a.get("system_prompt"))

print(f"agents={len(agents)} workflows={','.join(workflows)} nonempty_system_prompts={nonempty_prompts}")
PYEOF
}

# Runs the full command matrix against whatever revision is currently checked out, appending
# one line per command to $report_path.
run_matrix() {
  local report_path="$1"
  local cmd manifest_path exit_code facts

  : > "$report_path"
  for cmd in "${MATRIX[@]}"; do
    rm -rf "${PROJECT_ROOT:?}/target"

    set +e
    # shellcheck disable=SC2086 # $cmd is a fixed matrix entry, intentionally word-split.
    uv run abt $cmd --project-root "$PROJECT_ROOT" >"$CMD_LOG" 2>&1
    exit_code=$?
    set -e

    manifest_path="$PROJECT_ROOT/target/manifest.json"
    if [[ -f "$manifest_path" ]]; then
      facts="$(extract_facts "$manifest_path")"
    else
      facts="no-manifest"
    fi
    echo "abt ${cmd} | exit=${exit_code} | ${facts}" >>"$report_path"
  done
}

echo "== Revision 1/2: base ref '$BASE_REF' =="
git checkout --quiet "$BASE_REF"
run_matrix "$BASE_REPORT"

echo "== Revision 2/2: current branch (${ORIGINAL_BRANCH:-$ORIGINAL_SHA}) =="
git checkout --quiet "$ORIGINAL_SHA"
run_matrix "$HEAD_REPORT"

echo "== Diff: base ($BASE_REF) vs current (${ORIGINAL_BRANCH:-$ORIGINAL_SHA}) =="
if diff -u --label "base:$BASE_REF" --label "head:${ORIGINAL_BRANCH:-$ORIGINAL_SHA}" "$BASE_REPORT" "$HEAD_REPORT"; then
  echo "No differences — manifest contents match across both revisions for every command."
  exit 0
else
  echo "Differences found — see diff above. This is either a regression or a deliberate" >&2
  echo "behavioural change that belongs in the PR description. Investigate before merging." >&2
  exit 1
fi
