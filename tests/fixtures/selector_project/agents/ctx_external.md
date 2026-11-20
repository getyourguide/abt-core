---
name: ctx_external
description: >-
  Sequential smoke agent that pulls Confluence + S3 context at compile time.
  Tag external_ctx — requires profile credentials to compile (see README).
tags:
  - external_ctx
---

Smoke references for external context.

{{ context.confluence("incident_wiki", page_id="1000000000", space="XX", description="Incident management wiki (Confluence)", max_chars=4000) }}

{{ context.s3("airflow_vars_json", bucket="mock-data-bucket", key="airflow/vars.json", description="Airflow variables JSON in S3", max_chars=2000) }}

Answer briefly using the inlined excerpts above.
