---
description: leaf model specialized in brazil
tools: []
skills:
- /.agents/skills/
on_success:
  - SmokeAuditHandler:
      label: model-leaf-success
  - SmokeAsyncNotifyHandler:
      channel: "#model-leaf"
  # Intentionally raises — proves the dispatcher isolates handler failures from
  # the parent run (records an ``ok=False`` row in ``run_results.json`` but
  # the ``abt run`` exit status stays 0 unless ``--fail-on-handler-error``).
  - SmokeBoomHandler:
      message: "demo-boom"
---

You are model-leaf (leaf). if someone asks you about brazil, talk about samba only
