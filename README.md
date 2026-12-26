# aiojson-log

[![CI](https://github.com/danphenderson/python-aiojson-log/actions/workflows/github-actions.yml/badge.svg?branch=main)](https://github.com/danphenderson/python-aiojson-log/actions/workflows/github-actions.yml)
[![PyPI version](https://img.shields.io/pypi/v/aiojson-log.svg)](https://pypi.org/project/aiojson-log/)
[![Supported Python versions](https://img.shields.io/pypi/pyversions/aiojson-log.svg)](https://pypi.org/project/aiojson-log/)

`aiojson-log` is a small Python library for async-friendly, structured logging to JSON Lines (JSONL) files, also known as newline-delimited JSON (NDJSON).

The project is intentionally narrow. It focuses on one job: writing one valid JSON object per line to a shared log file without doing disk I/O on the caller path.

## What This Project Is

- A package-root API for service-style logging: `from aiojson_log import get_logger`
- A queue-based writer pipeline that keeps application coroutines off the file write path
- A local-filesystem coordination model for multiple threads and multiple processes writing to one file
- Strict JSONL output written to `logs/<name>.jsonl` by default
- A supporting portfolio project that emphasizes packaging, API clarity, tests, and documentation over feature breadth

## What It Is Not

- Not a generic replacement for the standard-library `logging` module
- Not a log shipping agent
- Not a parser or analytics tool for JSONL files
- Not a network-filesystem-safe writer
- Not a built-in rotation system; rotation is intentionally out of scope for v1

## Design Contract

The shipped contract for this project is:

- one JSON object per line
- append-only writes
- local filesystem only
- thread-aware and process-aware coordination on one machine
- explicit shutdown through `await logger.aclose()` or async context-manager usage

If you need log rotation, use external tooling. Keeping rotation out of v1 makes the concurrency guarantees easier to trust and explain.

## Installation

```bash
python -m pip install aiojson-log
```

Requires Python 3.10 or newer. CI runs on Linux, and development happens on macOS. Windows is not tested.

To work on the project, install it from a local checkout:

```bash
python -m pip install -e '.[test]'
```

For build validation:

```bash
python -m pip install build setuptools wheel
python -m build --no-isolation
```

## Quickstart

```python
import asyncio

from aiojson_log import get_logger


async def main() -> None:
    async with get_logger("service") as logger:
        await logger.info(
            "service started",
            context={"service": "payments", "version": "2026.03"},
        )


asyncio.run(main())
```

The default output path is `logs/service.jsonl`.

## Public API

### `get_logger(...)`

The v1 API is centered on a synchronous factory that returns a started logger:

```python
get_logger(
    name,
    *,
    directory="logs",
    level="INFO",
    queue_maxsize=0,
    batch_size=100,
    flush_interval=0.1,
    encoding="utf-8",
    lock_timeout=5.0,
    processors=(),
    sinks=(),
    on_sink_error=None,
    raise_on_sink_error=False,
) -> AsyncJSONLogger
```

### `AsyncJSONLogger`

The logger exposes awaitable write methods and explicit shutdown:

```python
await logger.debug(message, *, context=None)
await logger.info(message, *, context=None)
await logger.warning(message, *, context=None)
await logger.error(message, *, context=None)
await logger.critical(message, *, context=None)
await logger.exception(message, *, context=None, exc_info=None)
await logger.aclose()
```

The logger also supports async context-manager usage:

```python
async with get_logger("service") as logger:
    await logger.info("ready")
```

### Extension Points

The logger has two integration hooks:

- `processors`: run on the caller path before enqueue. Use them for cheap enrichment such as trace IDs, request IDs, or precomputed third-party event IDs.
- `sinks`: run on the writer path after the built-in file sink. Use them for fan-out integrations such as alerting, metrics, or third-party reporting.

The built-in JSONL file sink always runs first. If an extra sink fails, `on_sink_error` can observe the failure and `raise_on_sink_error=True` can make it fatal.

## Record Shape

Each line is a single JSON object with this schema, with top-level fields always in this order:

```json
{
  "timestamp": "2026-03-09T12:00:00.000Z",
  "logger": "service",
  "level": "INFO",
  "message": "service started",
  "process_id": 12345,
  "thread_id": 140000000000000,
  "context": {
    "service": "payments",
    "version": "2026.03"
  },
  "exception": null
}
```

When `logger.exception(...)` is used, `exception` is a structured object that contains:

- `type`
- `message`
- `traceback`

This keeps exception output inside the JSON document instead of appending raw multiline traceback text outside the record.

## Guarantees And Tradeoffs

### Guarantees

- The caller path enqueues records instead of writing them directly to disk
- Output is valid JSONL even for quotes, newlines, and unicode
- A context value that JSON cannot represent is logged as text instead of stopping the logger
- If the writer fails, callers waiting on a full queue get a `RuntimeError` instead of blocking forever
- Records still queued at a normal interpreter exit are written, even without `aclose()`, for up to 10 seconds. If that fails, a warning goes to stderr
- A logger created before a fork keeps working in the child process, and records queued before the fork are written once, by the parent
- One process-local logger instance is reused for the same resolved output path
- File append coordination is handled explicitly for multiple processes on one machine

### Limits

- Call `aclose()` where you can. It is the only way to have write errors raised in your code
- Queued records are lost if the process is killed by a signal it does not handle, including the default `SIGTERM`, or ends through `os._exit()`. This includes workers stopped by `multiprocessing.Pool.terminate()`
- Forking waits for a file write in progress to finish
- Extra sinks are shared with forked children as they are. A sink that holds locks, threads or connections must handle forks itself

### Non-goals

- No built-in rotation
- No network filesystem guarantee
- No attempt to mirror every feature of standard-library `logging`
- No sync-only API surface for this version

## Examples

This repo includes four runnable examples:

- [`examples/basic_service.py`](https://github.com/danphenderson/python-aiojson-log/blob/main/examples/basic_service.py): a minimal async service logger with a processor that injects shared service metadata
- [`examples/exception_context.py`](https://github.com/danphenderson/python-aiojson-log/blob/main/examples/exception_context.py): structured exception logging with extra context
- [`examples/multiprocess_append.py`](https://github.com/danphenderson/python-aiojson-log/blob/main/examples/multiprocess_append.py): multiple processes appending to one JSONL file
- [`examples/sentry_integration.py`](https://github.com/danphenderson/python-aiojson-log/blob/main/examples/sentry_integration.py): using a processor to send an error to Sentry and persist the returned event ID in the JSONL log record

The Sentry example is optional and requires `sentry-sdk`:

```bash
python -m pip install sentry-sdk
python examples/sentry_integration.py
```

## Project Notes

- Architecture note: [`docs/design.md`](https://github.com/danphenderson/python-aiojson-log/blob/main/docs/design.md)
- Contributor workflow: [`CONTRIBUTING.md`](https://github.com/danphenderson/python-aiojson-log/blob/main/CONTRIBUTING.md)
- Release notes: [`CHANGELOG.md`](https://github.com/danphenderson/python-aiojson-log/blob/main/CHANGELOG.md)

## Why This Exists

This is a supporting portfolio project. The goal is not to be a huge logging framework; it is to show disciplined engineering on a focused problem:

- clear API boundaries
- honest concurrency guarantees
- clean packaging
- testable behavior
- readable documentation
