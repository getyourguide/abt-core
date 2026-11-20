# test-judges

One agent, `ticket-router`, with a test suite that uses every kind of check:

| Test | Checks | Cost |
|---|---|---|
| `routes_cancelled_tour_to_refund` | `output`, `json_schema`, `python`, `not_contains` | free (exact) |
| `routes_legal_threat_to_escalation` | `output` | free (exact) |
| `asks_for_the_order_number` | `says` | one judge call |
| `refund_reply_matches_baseline` | `golden` (`baselines/refund_reply.md`) | one judge call |
| `stable_routing` | `output` with `runs: 3`, `pass_rate: 0.66` | three agent runs |

Prefer exact checks where they fit. Use `says` and `golden` for what a string match cannot decide.
The judge model is set in `abt.yaml` under `config.testing.judge_model_id`.

## Run

```bash
cp profiles.yaml.example profiles.yaml
export ANTHROPIC_API_KEY=...

abt compile
abt test --dry-run       # lists every case and its checks, no model call
abt test                 # live: agent runs plus judge calls
abt test -n asks_for_the_order_number
```

`abt test --dry-run` prints the plan, which includes:

```text
● Test suites

  ✓ ticket-router  cases=5
    · routes_cancelled_tour_to_refund  checks: 1x json_schema, 1x not_contains, 1x output, 1x python  prompt_chars=82
    · routes_legal_threat_to_escalation  checks: 1x output  prompt_chars=52
    · asks_for_the_order_number  checks: 1x says  prompt_chars=47
    · refund_reply_matches_baseline  checks: 1x golden  prompt_chars=60
    · stable_routing  checks: 1x output  prompt_chars=28
```

A live `abt test` prints `5 of 5 tests passed`.
