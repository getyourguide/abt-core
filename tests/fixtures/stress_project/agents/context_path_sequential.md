---
name: context_path_sequential
description: >-
  Sequential smoke agent: local + S3 context with max_chars to cap prompt size
  (`abt run -s context_path_sequential -p "…"`, no `+`). Omitting max_chars would inline
  the full documents.
tools: []
---

Sequential context smoke. Inlined excerpts via `max_chars` (no `content_path`).
Logical names differ from `context_path_supervisor` so compile-time context kwargs stay consistent per name.

{{ context.local('example_path_check_seq', max_chars=400, description='Local context snippet') }}

{{ context.s3('airflow_vars_seq', bucket='mock-data-bucket', key='airflow/vars.json', max_chars=400, description='S3 snippet') }}

Reply in one short sentence.
