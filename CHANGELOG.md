# Changelog

This project follows a simple, human-readable changelog format.

## [0.2.0] - 2026-12-25

Initial supporting-project redesign of `aiojson-log`.

### Added

- package-root documentation for the redesigned API
- a queue-based JSONL logging architecture note
- runnable examples for service logging, structured exception logging, and multi-process append behavior
- contributor instructions for local test and build workflows
- CI coverage for modern Python versions and package build validation

### Fixed

- records still queued at a normal interpreter exit are written instead of being lost when `aclose()` was not called
- loggers created before a fork write records from the child process instead of dropping them

### Changed

- **breaking:** `get_logger()` is synchronous and must not be awaited
- **breaking:** the default level is `INFO` instead of `DEBUG`
- **breaking:** `%`-style message arguments are replaced by the `context=` keyword
- **breaking:** the logger class is renamed from `AsyncJSONFileLogger` to `AsyncJSONLogger`
- the project contract is now explicitly JSONL-first
- the documented default output path is `logs/<name>.jsonl`
- the built-in file sink class is named `JSONLFileSink`
- record fields are written in schema order and context keys in the order given, instead of alphabetically
- concurrency guarantees are described as local-filesystem, thread-aware, and process-aware

### Removed

- built-in rotation from the documented v1 scope
- ambiguous “JSON-like log file” positioning from the public project description
