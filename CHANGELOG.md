# Changelog

This project follows a simple, human-readable changelog format.

## [0.2.0] - Planned

Initial supporting-project redesign of `aiojson-log`.

### Added

- package-root documentation for the redesigned API
- a queue-based NDJSON logging architecture note
- runnable examples for service logging, structured exception logging, and multi-process append behavior
- contributor instructions for local test and build workflows
- CI coverage for modern Python versions and package build validation

### Changed

- the project contract is now explicitly NDJSON-first
- the documented default output path is `logs/<name>.ndjson`
- concurrency guarantees are described as local-filesystem, thread-aware, and process-aware

### Removed

- built-in rotation from the documented v1 scope
- ambiguous “JSON-like log file” positioning from the public project description
