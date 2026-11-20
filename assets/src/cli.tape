# The README's CLI walkthrough: an agent in Markdown, a compile that catches a broken reference, then real runs.
# Commands are typed at a human pace and the # comments faster, so the story reads without a long wait.
Type "abt init" Enter
Sleep 2s
Hide
Type "demo_overlay" Enter
Sleep 500ms
Ctrl+L
Show
Type@12ms "# an agent is a Markdown file" Enter
Type "cat agents/reviewer.md" Enter
Sleep 4s
Ctrl+L
Type@12ms "# compile checks the wiring before a single token is spent" Enter
Type "abt compile" Enter
Sleep 2s
Type@12ms "# rename the analyst, and everything that points at it fails" Enter
Type "mv agents/analyst.md agents/analysts.md" Enter
Sleep 400ms
Type "abt compile" Enter
Sleep 3.5s
Type "mv agents/analysts.md agents/analyst.md" Enter
Ctrl+L
Type@12ms "# run the agent: the reviewer asks the analyst for help" Enter
Type `abt run -s reviewer -p "Review: revenue grew 40%, no citations."` Enter
Wait+Screen@90s /Tokens used/
Sleep 4s
Ctrl+L
Type@12ms "# test it: a model judges each answer against a plain sentence" Enter
Type "abt test" Enter
Wait+Screen@90s /tests passed/
Sleep 3.5s
Ctrl+L
Type@12ms "# wire a Slack workflow around it" Enter
Type "abt graph review_thread" Enter
Sleep 4s
Ctrl+L
Type@12ms "# run it end to end with a stand-in thread and nothing posted" Enter
Type@22ms `abt dispatch -s review_thread --skip-exposures --mock-source slack_thread="Ana: Revenue grew 40%. Ben: Source?"` Enter
Wait+Screen@90s /Workflow 'review_thread' nodes/
Sleep 6s
