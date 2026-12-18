# Changelog

All notable changes to abt-core are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/). Before 1.0, breaking changes land on minor
version bumps (see the [stability policy](CONTRIBUTING.md#stability-policy)).

## [Unreleased]

No releases yet.

### Fixed

- A run no longer ends when Anthropic rejects a replayed turn for altered thinking blocks (`thinking … blocks in the latest assistant message cannot be modified`). The call is retried with fewer thinking blocks.
