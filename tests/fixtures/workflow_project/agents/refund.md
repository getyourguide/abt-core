---
name: refund
description: Branch leaf — resolves the refund and redacts PII before its own exposure fires
transformers: [pii_redact]
approvals:
  use: local_file_gate
---

Resolve the refund.
