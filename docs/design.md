# Design Notes

## Goal

`aiojson-log` is designed to make one narrow workflow trustworthy:

- async application code produces structured records
- a background writer owns file I/O
- multiple threads and multiple processes can append to the same local log file
- every line stays valid JSON

## Why The Project Uses JSONL

JSONL keeps the storage format simple:

- one record equals one line
- records can be tailed with normal Unix tools
- each record is independently parseable with `json.loads`
- the writer never has to reopen and rewrite a large JSON array

The package uses the `.jsonl` extension to make the format explicit.

Keys are not sorted. Record fields follow the schema order and context keys keep the order the caller gave, which avoids sorting work on every record.

## Write Pipeline

The intended pipeline is:

1. Application code calls `await logger.info(...)` or another async method.
2. The logger builds a `LogEvent` in memory.
3. Optional processors enrich the event before enqueue.
4. The event is enqueued into a thread-safe in-memory queue.
5. A background writer thread drains queued records in batches.
6. The built-in file sink writes JSONL lines under a file lock.
7. Optional extra sinks can fan the same batch out to third-party integrations.

This keeps file writes out of the coroutine call path while still preserving backpressure when the queue reaches capacity.

## Process Exit And Forks

The writer is a daemon thread, so Python does not wait for it at exit. An exit hook closes every open logger instead, with one time limit shared by all of them so that a stuck sink cannot block exit forever. `multiprocessing` children clear or skip `atexit` hooks depending on the Python version, so the hook is also registered as a `multiprocessing` finalizer.

Threads do not survive a fork. Around each fork:

- before: every logger's file lock is taken, so no batch is half written when memory is copied
- in the parent: the locks are released and logging continues
- in the child: each logger gets an empty queue, new locks and, on its first record, a new writer thread

The child drops the queued records it inherited because the parent still writes them. Keeping them would duplicate lines.

## Extension Model

The integration model is split on purpose:

- processors run before enqueue and are meant for cheap event enrichment
- sinks run on the writer side and are meant for batch delivery or fan-out

This keeps the built-in file sink simple while giving third-party integrations a clear place to plug in without editing the core logger logic.

## Why There Is No Built-in Rotation

Rotation is intentionally left out of v1.

Timed or size-based rotation adds coordination complexity when more than one process can write to the same file. Removing that feature keeps the concurrency story simpler and easier to trust. If log rotation is needed, use external tooling and keep the library focused on safe append-only writes.

## Concurrency Model

The package is meant for:

- multiple coroutines in one process
- multiple threads in one process
- multiple local processes writing to the same file on one machine

The package is not meant for:

- network filesystems
- cross-machine shared volumes
- remote transport or ingestion

## Exception Handling

`logger.exception(...)` should keep exception information inside the JSON record. The writer should never append raw traceback text outside the JSON payload because that breaks JSONL parsing and makes downstream tooling unreliable.

## Supporting Project Framing

This repository is intentionally small. Its value is in doing a focused job correctly and documenting the tradeoffs clearly:

- package installability
- explicit lifecycle management
- structured output
- concurrency boundaries
- runnable examples and tests
