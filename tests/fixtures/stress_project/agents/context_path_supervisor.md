---
name: context_path_supervisor
description: Supervisor for context path smoke — has subagent + local context (file tools on).
tools: []
subagents:
  - context_path_leaf
---

{{ context.local('example_path_check', description='Verify target/run_results/context path') }}

{{ context.s3('airflow_vars_json', bucket='mock-data-bucket', key='airflow/vars.json', description='Airflow variables JSON (S3)') }}

{{ context.confluence('incident-management-wiki', page_id='1000000000', space='XX', description='Incident Management wiki (Confluence path smoke)') }}

Delegate minimal check to `context_path_leaf`.
