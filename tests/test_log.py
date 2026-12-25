import asyncio
import json
import multiprocessing as mp
import queue
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

import pytest

from aiojson_log import AsyncJSONLogger, LogEvent, get_logger


async def _read_records(log_path: Path) -> list[dict]:
    lines = log_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


class CollectingSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []

    def emit_batch(self, events: Sequence[LogEvent]) -> None:
        self.events.extend(events)


class FailingSink:
    def emit_batch(self, events: Sequence[LogEvent]) -> None:
        raise RuntimeError(f"failing sink received {len(events)} event(s)")


class GatedFailingSink:
    """Hold the writer inside a batch until released, then make it fail."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def emit_batch(self, events: Sequence[LogEvent]) -> None:
        self.entered.set()
        self.release.wait(timeout=5)
        raise RuntimeError("gated sink failed")


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no string form")

    __repr__ = __str__


def _circular() -> dict[str, Any]:
    value: dict[str, Any] = {}
    value["self"] = value
    return value


async def _logger_with_full_queue(tmp_path: Path, name: str, sink: GatedFailingSink) -> AsyncJSONLogger:
    logger = get_logger(
        name,
        directory=tmp_path,
        queue_maxsize=1,
        batch_size=1,
        sinks=(sink,),
        raise_on_sink_error=True,
    )
    await logger.info("in flight")
    assert await asyncio.to_thread(sink.entered.wait, 5)
    await logger.info("queued")
    return logger


def _multiprocess_worker(directory: str, name: str, count: int) -> None:
    logger = get_logger(name, directory=directory, flush_interval=0.01, batch_size=10)

    async def main() -> None:
        for index in range(count):
            await logger.info(
                f"process message {index}",
                context={"worker": mp.current_process().name, "sequence": index},
            )
        await logger.aclose()

    asyncio.run(main())


@pytest.mark.asyncio
async def test_basic_log_record_is_valid_jsonl(tmp_path: Path) -> None:
    logger = get_logger("service", directory=tmp_path)
    await logger.info("service started", context={"component": "api"})
    await logger.aclose()

    records = await _read_records(tmp_path / "service.jsonl")

    assert records == [
        {
            "context": {"component": "api"},
            "exception": None,
            "level": "INFO",
            "logger": "service",
            "message": "service started",
            "process_id": records[0]["process_id"],
            "thread_id": records[0]["thread_id"],
            "timestamp": records[0]["timestamp"],
        }
    ]


@pytest.mark.asyncio
async def test_default_output_is_jsonl_with_unsorted_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    async with get_logger("defaults") as logger:
        await logger.info("ordered", context={"zebra": 1, "apple": 2})

    records = await _read_records(tmp_path / "logs" / "defaults.jsonl")
    assert list(records[0]) == [
        "timestamp",
        "logger",
        "level",
        "message",
        "process_id",
        "thread_id",
        "context",
        "exception",
    ]
    assert list(records[0]["context"]) == ["zebra", "apple"]


@pytest.mark.asyncio
async def test_messages_with_special_characters_round_trip(tmp_path: Path) -> None:
    logger = get_logger("escape", directory=tmp_path)
    message = 'quote " newline\nunicode snowman \u2603'
    await logger.info(message, context={"emoji_like": "\u2603"})
    await logger.aclose()

    records = await _read_records(tmp_path / "escape.jsonl")

    assert records[0]["message"] == message
    assert records[0]["context"] == {"emoji_like": "\u2603"}


@pytest.mark.asyncio
async def test_record_processors_can_enrich_events(tmp_path: Path) -> None:
    def add_trace(event: LogEvent) -> LogEvent:
        event.context["trace_id"] = "trace-123"
        return event

    logger = get_logger("processors", directory=tmp_path, processors=(add_trace,))
    await logger.info("processed")
    await logger.aclose()

    records = await _read_records(tmp_path / "processors.jsonl")
    assert records[0]["context"] == {"trace_id": "trace-123"}


@pytest.mark.asyncio
async def test_exception_logging_stays_single_line_jsonl(tmp_path: Path) -> None:
    logger = get_logger("exceptions", directory=tmp_path)

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        await logger.exception("request failed", context={"endpoint": "/health"})

    await logger.aclose()

    raw_lines = (tmp_path / "exceptions.jsonl").read_text(encoding="utf-8").splitlines()

    assert len(raw_lines) == 1

    record = json.loads(raw_lines[0])
    assert record["message"] == "request failed"
    assert record["exception"]["type"] == "RuntimeError"
    assert record["exception"]["message"] == "boom"
    assert "RuntimeError: boom" in record["exception"]["traceback"]
    assert record["context"] == {"endpoint": "/health"}


@pytest.mark.asyncio
async def test_get_logger_reuses_instances_without_duplicate_output(tmp_path: Path) -> None:
    logger_a = get_logger("shared", directory=tmp_path)
    logger_b = get_logger("shared", directory=tmp_path)

    assert logger_a is logger_b

    await logger_a.info("one record")
    await logger_b.aclose()

    records = await _read_records(tmp_path / "shared.jsonl")
    assert [record["message"] for record in records] == ["one record"]


@pytest.mark.asyncio
async def test_custom_sinks_receive_batched_log_events(tmp_path: Path) -> None:
    sink = CollectingSink()
    logger = get_logger("custom-sink", directory=tmp_path, sinks=(sink,))

    await logger.error("sink event", context={"kind": "custom"})
    await logger.aclose()

    assert len(sink.events) == 1
    assert sink.events[0].message == "sink event"
    assert sink.events[0].context == {"kind": "custom"}


@pytest.mark.asyncio
async def test_aclose_flushes_and_closed_logger_can_be_recreated(tmp_path: Path) -> None:
    first = get_logger("reopen", directory=tmp_path)
    await first.info("before close")
    await first.aclose()

    with pytest.raises(RuntimeError):
        await first.info("after close")

    second = get_logger("reopen", directory=tmp_path)
    await second.info("after reopen")
    await second.aclose()

    records = await _read_records(tmp_path / "reopen.jsonl")
    assert [record["message"] for record in records] == ["before close", "after reopen"]


@pytest.mark.asyncio
async def test_concurrent_async_tasks_preserve_record_count(tmp_path: Path) -> None:
    logger = get_logger("tasks", directory=tmp_path, batch_size=10, flush_interval=0.01)

    async def worker(worker_id: int) -> None:
        for index in range(15):
            await logger.info("task event", context={"worker": worker_id, "index": index})

    await asyncio.gather(*(worker(worker_id) for worker_id in range(4)))
    await logger.aclose()

    records = await _read_records(tmp_path / "tasks.jsonl")
    assert len(records) == 60


@pytest.mark.asyncio
async def test_threaded_callers_preserve_record_count(tmp_path: Path) -> None:
    logger = get_logger("threads", directory=tmp_path, batch_size=10, flush_interval=0.01)

    def thread_worker(worker_id: int) -> None:
        async def run() -> None:
            for index in range(10):
                await logger.info("thread event", context={"worker": worker_id, "index": index})

        asyncio.run(run())

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(thread_worker, worker_id) for worker_id in range(4)]
        for future in futures:
            future.result()

    await logger.aclose()

    records = await _read_records(tmp_path / "threads.jsonl")
    assert len(records) == 40


@pytest.mark.asyncio
async def test_backpressure_path_waits_without_losing_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logger = get_logger("backpressure", directory=tmp_path, queue_maxsize=1, batch_size=1, flush_interval=0.01)

    original_put_nowait = logger._queue.put_nowait
    call_count = {"count": 0}

    def flaky_put_nowait(item: object) -> None:
        if call_count["count"] == 0:
            call_count["count"] += 1
            raise queue.Full
        original_put_nowait(item)

    monkeypatch.setattr(logger._queue, "put_nowait", flaky_put_nowait)

    await logger.info("first")
    await logger.aclose()

    records = await _read_records(tmp_path / "backpressure.jsonl")
    assert [record["message"] for record in records] == ["first"]


@pytest.mark.asyncio
async def test_extra_sink_failures_can_be_handled_without_breaking_file_logging(tmp_path: Path) -> None:
    errors: list[str] = []

    def on_sink_error(_sink: object, events: Sequence[LogEvent], exc: BaseException) -> None:
        errors.append(f"{len(events)}:{exc}")

    logger = get_logger(
        "sink-errors",
        directory=tmp_path,
        sinks=(FailingSink(),),
        on_sink_error=on_sink_error,
    )
    await logger.error("still persisted")
    await logger.aclose()

    records = await _read_records(tmp_path / "sink-errors.jsonl")
    assert [record["message"] for record in records] == ["still persisted"]
    assert errors == ["1:failing sink received 1 event(s)"]


@pytest.mark.asyncio
async def test_raise_on_sink_error_propagates_custom_sink_failures(tmp_path: Path) -> None:
    logger = get_logger(
        "sink-raise",
        directory=tmp_path,
        sinks=(FailingSink(),),
        raise_on_sink_error=True,
    )
    await logger.error("raise sink error")

    with pytest.raises(RuntimeError, match="writer thread failed"):
        await logger.aclose()

    records = await _read_records(tmp_path / "sink-raise.jsonl")
    assert [record["message"] for record in records] == ["raise sink error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "encoding", "expected"),
    [
        pytest.param({1: "a", "b": 2}, "utf-8", {"1": "a", "b": 2}, id="mixed-key-types"),
        pytest.param({(1, 2): "a"}, "utf-8", "{(1, 2): 'a'}", id="tuple-key"),
        pytest.param(_circular(), "utf-8", "{'self': {...}}", id="circular-reference"),
        pytest.param(Unprintable(), "utf-8", "<unserializable Unprintable>", id="broken-str"),
        pytest.param("\ud800", "utf-8", "\ud800", id="lone-surrogate"),
        pytest.param("\u2603", "latin-1", "\u2603", id="outside-file-encoding"),
    ],
)
async def test_unserializable_context_does_not_stop_the_writer(
    tmp_path: Path, value: Any, encoding: str, expected: Any
) -> None:
    logger = get_logger("bad-record", directory=tmp_path, encoding=encoding)
    await logger.info("before")
    await logger.info("bad", context={"kept": 1, "value": value})
    await logger.info("after")
    await logger.aclose()

    records = await _read_records(tmp_path / "bad-record.jsonl")
    assert [record["message"] for record in records] == ["before", "bad", "after"]
    assert records[1]["context"] == {"kept": 1, "value": expected}


@pytest.mark.asyncio
async def test_blocked_caller_gets_an_error_when_the_writer_fails(tmp_path: Path) -> None:
    sink = GatedFailingSink()
    logger = await _logger_with_full_queue(tmp_path, "blocked-caller", sink)

    blocked = asyncio.create_task(logger.info("blocked"))
    await asyncio.sleep(0.05)
    assert not blocked.done()
    sink.release.set()

    with pytest.raises(RuntimeError, match="writer thread failed"):
        await asyncio.wait_for(blocked, timeout=5)
    with pytest.raises(RuntimeError, match="writer thread failed"):
        await logger.aclose()


@pytest.mark.asyncio
async def test_aclose_returns_when_the_writer_fails_with_a_full_queue(tmp_path: Path) -> None:
    sink = GatedFailingSink()
    logger = await _logger_with_full_queue(tmp_path, "blocked-close", sink)

    closing = asyncio.create_task(logger.aclose())
    await asyncio.sleep(0.05)
    assert not closing.done()
    sink.release.set()

    with pytest.raises(RuntimeError, match="writer thread failed"):
        await asyncio.wait_for(closing, timeout=5)


def test_packaging_install_smoke(tmp_path: Path) -> None:
    target = tmp_path / "install"
    repo_root = Path(__file__).resolve().parents[1]

    install = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            ".",
            "--no-deps",
            "--no-build-isolation",
            "-t",
            str(target),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert install.returncode == 0

    code = f"""
import sys
sys.path = [{str(target)!r}] + [path for path in sys.path if path not in ('', {str(repo_root)!r})]
import aiojson_log
from aiojson_log import AsyncJSONLogger, LogEvent, NDJSONFileSink, get_logger
assert aiojson_log.__file__.startswith({str(target)!r})
assert callable(get_logger)
assert AsyncJSONLogger.__name__ == 'AsyncJSONLogger'
assert LogEvent.__name__ == 'LogEvent'
assert NDJSONFileSink.__name__ == 'NDJSONFileSink'
"""
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )


def test_multiprocess_writes_remain_parseable(tmp_path: Path) -> None:
    ctx = mp.get_context("spawn")
    processes = [
        ctx.Process(target=_multiprocess_worker, args=(str(tmp_path), "multiprocess", 20), name=f"worker-{index}")
        for index in range(3)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=20)
        assert process.exitcode == 0

    lines = (tmp_path / "multiprocess.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]

    assert len(records) == 60
    assert {record["context"]["worker"] for record in records} == {"worker-0", "worker-1", "worker-2"}
