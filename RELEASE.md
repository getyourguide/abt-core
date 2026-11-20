# Release process

1. In `pyproject.toml`, update `version` (and update `uv.lock` so the `abt-core` package version matches).
2. Create a release via the GitHub UI:
   - Set the tag to match the version (e.g. `v0.1.0`).
   - Set the title to match the version.

Before tagging, check the artifacts locally: `uv build`, then `uvx twine check --strict dist/*`. Use uv 0.13 or newer. Older uv fails the sdist step.

Publishing to PyPI is handled by `.github/workflows/publish.yml` when a release is published. It uses PyPI trusted publishing, so GitHub stores no PyPI token. The workflow refuses to build unless the Lint and Unit Tests workflows have a successful `push` run on `main` for the tagged commit, so tag a commit that is green on `main`, and unless the tag equals the `pyproject.toml` version (`v` plus the version). Publishing then waits for the `pypi` environment's required reviewer.

## One-time setup before the first PyPI release

1. On pypi.org, add a pending publisher for the project `abt-core`: owner `getyourguide`, repository `abt-core`, workflow `publish.yml`, environment `pypi`.
2. In the repository settings, create the `pypi` environment, add at least one required reviewer, and restrict deployments to the `v*` tags. This environment is what stops anyone with write access from publishing by creating a release.
3. Add a tag ruleset (Settings → Rules) that limits who can create `v*` tags.
4. Delete the `PYPI_API_TOKEN` repository secret if it still exists.

## Going public

Do these when the repository goes public, in this order:

1. Change the visibility to public (Settings → General).
2. Enable GitHub Pages with the source set to GitHub Actions (Settings → Pages). The docs workflow deploys there.
3. Enable private vulnerability reporting, secret scanning and push protection (Settings → Code security). `SECURITY.md` points reporters to it.

## After the first PyPI release

Switch the install command from `git+https` to `uv pip install "abt-core[all]"`. Find every occurrence with `git grep -n "git+https://github.com/getyourguide/abt-core"`. That includes the install hints the CLI prints. Then add a PyPI version badge to `README.md`.
