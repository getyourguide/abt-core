# slack-workflow

Reads a Slack thread, summarizes it and posts the summary back to the thread.

```text
triggers/slack_mention.yaml  ->  sources/slack_thread.yaml  ->  prompts/summarize_thread.md  ->  agents/thread-summarizer.md  ->  exposures/slack_reply.yaml
```

The thread comes from `channel_id` and `thread_ts` in `abt.yaml` (`vars:`). Override them per run
with `--vars 'channel_id: C0123456789, thread_ts: "1700000000.000100"'`.

## Run

```bash
cp profiles.yaml.example profiles.yaml
export ANTHROPIC_API_KEY=... SLACK_BOT_TOKEN=...

abt compile
abt graph summarize_thread
```

`abt graph summarize_thread` prints:

```text
summarize_thread
Read a Slack thread, summarize it, and post the summary back to the thread.
trigger: slack_mention

slack_thread → summarize_thread → thread-summarizer → slack_reply → END

Trigger vars
  channel_id  {{ event.scope_id }}
  thread_ts  {{ event.thread_id }}
```

Run the workflow with a stubbed thread and no Slack post. This calls the model once:

```bash
abt dispatch -s summarize_thread --skip-exposures \
  --mock-sources '{slack_thread: "Ana: Ship the new checkout on Friday?\nBen: QA found one payments blocker, fix ready Thursday.\nAna: Ship Friday if QA signs off Thursday evening. Ben to confirm."}'
```

```text
✓ [1/4] slack_thread done in 0ms
✓ [2/4] summarize_thread done in 0ms
✓ [3/4] thread-summarizer done in 1.3s  ·  221 in · 117 out
✓ [4/4] slack_reply done in 0ms

*Decisions*
- Ship the new checkout on Friday, provided QA signs off on Thursday evening.
...
```

Drop both flags and pass real `--vars` to read a live thread and post the reply. The bot token needs
`channels:history` (or `groups:history`) and `chat:write`.

## Run it on events

`triggers/slack_mention.yaml` starts the workflow when someone mentions the bot in a thread, and binds the event's channel and thread to `channel_id` and `thread_ts`. It ships with `enabled: false`, so nothing polls Slack until you decide. `abt watch list` shows it:

```text
slack_mention  [slack] (disabled) → workflow summarize_thread  (triggers/slack_mention.yaml)
```

To arm it, put your channel IDs in the trigger, set `enabled: true` and run `abt watch run --all`.
