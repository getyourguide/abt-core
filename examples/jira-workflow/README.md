# jira-workflow

Reads a Jira issue, triages it, then comments the result on the issue and moves it to a triage status.

```text
triggers/jira_new_issue.yaml  ->  sources/jira_issue.yaml  ->  prompts/triage_issue.md  ->  agents/issue-triager.md  ->  exposures/jira_triage.yaml
```

`issue_key` and `triage_transition` live in `abt.yaml` (`vars:`). Override per run with
`--vars 'issue_key: PROJ-123'`. The transition name must exist in your project's workflow.

## Run

```bash
cp profiles.yaml.example profiles.yaml
export ANTHROPIC_API_KEY=... ATLASSIAN_USERNAME=you@example.com ATLASSIAN_API_TOKEN=...
# optional: export ATLASSIAN_URL=https://your-org.atlassian.net

abt compile
abt graph triage_issue
```

`abt graph triage_issue` prints:

```text
triage_issue
Read a Jira issue, triage it, then comment and transition it.
trigger: jira_new_issue

jira_issue → triage_issue → issue-triager → jira_triage → END

Trigger vars
  issue_key  {{ event.scope_id }}
```

Run the workflow with a stubbed issue and no Jira write. This calls the model once:

```bash
abt dispatch -s triage_issue --skip-exposures \
  --mock-sources '{jira_issue: "PROJ-1: Checkout fails with HTTP 500 for all EU customers since 09:00. No workaround."}'
```

```text
✓ [3/4] issue-triager done in 1.4s  ·  243 in · 148 out

Priority: Highest
Category: Bug
Reason: ...
Next step: ...
```

Drop both flags and pass `--vars 'issue_key: PROJ-123'` to triage a real issue.

## Run it on events

`triggers/jira_new_issue.yaml` starts the workflow for every new issue the JQL matches, and binds the issue key to `issue_key`. It ships with `enabled: false`, so nothing polls Jira until you decide. `abt watch list` shows it:

```text
jira_new_issue  [jira] (disabled) → workflow triage_issue  (triggers/jira_new_issue.yaml)
```

To arm it, set your project in `jql`, set `enabled: true` and run `abt watch run --all`.
