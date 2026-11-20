.PHONY: sync lint typecheck test test-integration docs

.DEFAULT_GOAL := lint

# The unit suite needs the optional extras (Databricks, Jira, ...); a plain `uv sync` skips them.
sync:
	uv sync --locked --all-extras --all-groups

lint: sync
	uv run ruff check src tests packages
	uv run ruff format --check src tests packages
	uv run lint-imports

# Same invocation as CI; the rest of src/abt is not strict-clean yet.
typecheck: sync
	uv run mypy src/abt/contracts src/abt/sdk --strict --follow-imports=silent

test: sync
	uv run coverage run -m pytest tests/unit -v --tb=short
	uv run coverage report --fail-under=80 --skip-empty

test-integration: sync
	ABT_INTEGRATION_TESTS=1 uv run pytest tests/integration -m integration -v --tb=short

docs: sync
	uv run mkdocs build --strict
