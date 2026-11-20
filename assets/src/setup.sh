# Sourced by the tapes (from the repository root) before recording starts.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export PATH="$REPO/.venv/bin:$PATH"
export PS1='\[\e[1;32m\]$\[\e[0m\] '
export FORCE_COLOR=1 CLICOLOR_FORCE=1

DEMO_DIR="/tmp/my-agents"
rm -rf "$DEMO_DIR" && mkdir -p "$DEMO_DIR" && cd "$DEMO_DIR" || return

# Wraps abt for the recording only. `init` and `compile` print machine-specific paths, so those lines are dropped;
# every other command runs untouched. A real bench run spends model tokens and its numbers move, so `bench`
# prints the sample report instead.
abt() {
  case "$1" in
    bench) python "$REPO/assets/src/bench_sample.py" ;;
    init) command abt init 2>&1 | sed -e '/^Next steps/,$d' -e 's|^Project scaffolded at: .*|Project scaffolded at: my-agents/|' ;;
    compile)
      command abt "$@" 2>&1 | sed "s/^ERROR:/$(printf '\033[1;31m')ERROR:$(printf '\033[0m')/" |
        grep -v "Manifest cache\|Manifest written\|Compiled . file\|Compiled to\|Running with\|Manifest ready" ;;
    *) command abt "$@" ;;
  esac
}

# A profile in its own folder, so the credentials never sit in the project and never appear on screen. The key (and
# a gateway URL, if you use one) come from the environment: export ANTHROPIC_API_KEY before running render.sh.
PROFILES="$(mktemp -d)"
{
  echo "my-agents:"
  echo "  target: dev"
  echo "  outputs:"
  echo "    dev:"
  echo "      model_id: anthropic:claude-haiku-5-5"
  echo "      max_tokens: 4096"
  echo "      credentials:"
  echo "        anthropic:"
  echo "          api_key: \"{{ env_var('ANTHROPIC_API_KEY') }}\""
  [ -n "${ANTHROPIC_BASE_URL:-}" ] && echo "          base_url: \"{{ env_var('ANTHROPIC_BASE_URL') }}\""
} > "$PROFILES/profiles.yaml"
export ABT_PROFILES_DIR="$PROFILES"

# After `abt init`, the recording adds a Slack workflow around the starter's reviewer agent. The trigger, source and
# exposure are the ones from examples/slack-workflow; the rest is written here.
demo_overlay() {
  local example="$REPO/examples/slack-workflow"
  mkdir -p sources exposures triggers workflows
  cp "$example/sources/slack_thread.yaml" sources/
  cp "$example/exposures/slack_reply.yaml" exposures/
  cp "$example/triggers/slack_mention.yaml" triggers/
  cat > abt.yaml <<'YAML'
profile: my-agents

paths:
  agents: agents
  prompts: prompts
  tests: tests
  sources: sources
  exposures: exposures
  workflows: workflows

vars:
  channel_id: C0EXAMPLE01
  thread_ts: "1700000000.000100"
YAML
  cat > workflows/review_thread.yaml <<'YAML'
description: Read a Slack thread, review it, and reply in the thread.
trigger:
  slack_mention:
    vars:
      channel_id: "{{ event.scope_id }}"
      thread_ts: "{{ event.thread_id }}"
steps: [slack_thread, review_thread, reviewer, slack_reply]
YAML
  cat > prompts/review_thread.md <<'MD'
Review what this Slack thread claims.

{{ upstream('slack_thread') }}
MD
  # A short, line-by-line answer keeps the output inside the terminal width.
  cat > agents/reviewer.md <<'MD'
---
description: Reviews a document, asking the analyst for its key facts first.
subagents:
- analyst
---

You are the reviewer. Ask the `analyst` for the key facts in the document, then reply with a
verdict and two reasons, one per line, each under 90 characters.
MD
  # The judge sometimes calls a multi-line answer "not short", so the check asks for a verdict only.
  cat > tests/reviewer.yaml <<'YAML'
agents:
  - agent: reviewer
    tests:
      - name: gives_a_verdict
        prompt: "Review this text: 'Revenue grew 40%, no source given.'"
        says: [gives a verdict about the text]
YAML
  rm -f profiles.yaml
}
clear
