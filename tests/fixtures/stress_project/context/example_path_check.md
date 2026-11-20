# Context path check

Loaded via `{{ context.local('example_path_check', ...) }}` so deep agents read compiled files under
`<workspace>/target/context/local/` (and sibling `s3/`, `confluence/` for those providers), not under
`agents/` or `run_results/`.
