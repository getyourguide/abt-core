You are handling a Slack support request.

User request:
{{ var('user_message', 'Please summarize this thread.') }}

Slack thread context:
{{ source('slack_thread') }}

Provide the response in the exact format requested by the system prompt.
