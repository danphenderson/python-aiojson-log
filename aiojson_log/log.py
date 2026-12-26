from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import queue
import sys
import threading
import time
import traceback
import weakref
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from multiprocessing import util as mp_util
from multiprocessing.process import parent_process
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Mapping, Protocol, Sequence

import portalocker


JSONScalar = str | int | float | bool | None
JSONValue = JSONScalar | list["JSONValue"] | dict[str, "JSONValue"]
ExceptionInfo = tuple[type[BaseException] | None, BaseException | None, TracebackType | None]

_STOP = object()
_WRITER_CHECK_INTERVAL = 0.1
_EXIT_FLUSH_TIMEOUT = 10.0
_LOGGER_REGISTRY: dict[Path, "AsyncJSONLogger"] = {}
_LOGGER_REGISTRY_LOCK = threading.Lock()
# Every logger in this process, including ones built without get_logger(). Take the registry lock first.
_ALL_LOGGERS: weakref.WeakSet["AsyncJSONLogger"] = weakref.WeakSet()
_ALL_LOGGERS_LOCK = threading.Lock()


def _normalize_level(level: int | str) -> tuple[int, str]:
    if isinstance(level, int):
        if level < 0:
            raise ValueError("level must be non-negative")
        return level, logging.getLevelName(level)

    normalized = level.upper()
    numeric = logging._nameToLevel.get(normalized)  # type: ignore[attr-defined]
    if numeric is None:
        raise ValueError(f"unsupported log level: {level!r}")
    return numeric, normalized


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalize_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    if context is None:
        return {}
    return {str(key): value for key, value in context.items()}


def _coerce_exc_info(exc_info: Any) -> ExceptionInfo | None:
    if exc_info is None:
        exc_type, exc_value, exc_tb = sys.exc_info()
    elif exc_info is True:
        exc_type, exc_value, exc_tb = sys.exc_info()
    elif isinstance(exc_info, BaseException):
        exc_type = type(exc_info)
        exc_value = exc_info
        exc_tb = exc_info.__traceback__
    elif isinstance(exc_info, tuple) and len(exc_info) == 3:
        exc_type, exc_value, exc_tb = exc_info
    else:
        raise TypeError("exc_info must be None, True, an exception instance, or a 3-item exception tuple")

    if exc_value is None:
        return None

    if exc_type is None:
        exc_type = type(exc_value)

    return exc_type, exc_value, exc_tb


def _serialize_exception(exc_info: ExceptionInfo | None) -> dict[str, str] | None:
    if exc_info is None:
        return None

    exc_type, exc_value, exc_tb = exc_info
    return {
        "type": exc_type.__name__,
        "message": str(exc_value),
        "traceback": "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
    }


@dataclass(slots=True)
class LogEvent:
    timestamp: str
    logger: str
    level: str
    message: str
    process_id: int
    thread_id: int
    context: dict[str, Any]
    exception: dict[str, str] | None
    exc_info: ExceptionInfo | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "logger": self.logger,
            "level": self.level,
            "message": self.message,
            "process_id": self.process_id,
            "thread_id": self.thread_id,
            "context": self.context,
            "exception": self.exception,
        }


def _dump_record(record: dict[str, Any], *, ensure_ascii: bool = False) -> str:
    return json.dumps(record, ensure_ascii=ensure_ascii, default=str)


def _json_safe(value: Any) -> Any:
    """Return a JSON-compatible copy of value, degrading to its repr and then to a placeholder."""
    try:
        # The round trip leaves only plain JSON types, so the result can always be serialized again.
        return json.loads(json.dumps(value, default=str))
    except Exception:
        pass
    try:
        return repr(value)
    except Exception:
        return f"<unserializable {type(value).__name__}>"


def _serialize_event(event: LogEvent, encoding: str) -> str:
    """Serialize one event without letting its contents raise, since that would stop the writer thread."""
    record = event.to_dict()
    try:
        line = _dump_record(record)
    except Exception:
        # Convert context values one by one so a single bad value does not cost the others.
        if isinstance(event.context, dict):
            record["context"] = {str(_json_safe(key)): _json_safe(value) for key, value in event.context.items()}
        record = {key: _json_safe(value) for key, value in record.items()}
        line = _dump_record(record)

    try:
        line.encode(encoding)
    except UnicodeEncodeError:
        line = _dump_record(record, ensure_ascii=True)
    return line


class RecordProcessor(Protocol):
    def process(self, event: LogEvent) -> LogEvent: ...


class Sink(Protocol):
    def emit_batch(self, events: Sequence[LogEvent]) -> None: ...


RecordProcessorLike = RecordProcessor | Callable[[LogEvent], LogEvent]
SinkErrorHandler = Callable[[Sink, Sequence[LogEvent], BaseException], None]


def _run_processor(processor: RecordProcessorLike, event: LogEvent) -> LogEvent:
    if hasattr(processor, "process"):
        result = processor.process(event)
    else:
        result = processor(event)

    if not isinstance(result, LogEvent):
        raise TypeError("record processors must return a LogEvent instance")
    return result


class JSONLFileSink:
    def __init__(self, path: Path, lock_path: Path, encoding: str = "utf-8", lock_timeout: float = 5.0):
        self._path = path
        self._lock_path = lock_path
        self._encoding = encoding
        self._lock_timeout = lock_timeout

    def emit_batch(self, events: Sequence[LogEvent]) -> None:
        payload = "".join(_serialize_event(event, self._encoding) + "\n" for event in events)
        if not payload:
            return

        with portalocker.Lock(self._lock_path, mode="a", timeout=self._lock_timeout, encoding=self._encoding):
            with self._path.open("a", encoding=self._encoding, newline="\n") as handle:
                handle.write(payload)
                handle.flush()


@dataclass(frozen=True)
class LoggerConfig:
    name: str
    directory: Path = Path("logs")
    level: int | str = "INFO"
    queue_maxsize: int = 0
    batch_size: int = 100
    flush_interval: float = 0.1
    encoding: str = "utf-8"
    lock_timeout: float = 5.0
    processors: tuple[RecordProcessorLike, ...] = ()
    sinks: tuple[Sink, ...] = ()
    on_sink_error: SinkErrorHandler | None = None
    raise_on_sink_error: bool = False

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("name must not be empty")
        if self.queue_maxsize < 0:
            raise ValueError("queue_maxsize must be >= 0")
        if self.batch_size <= 0:
            raise ValueError("batch_size must be > 0")
        if self.flush_interval < 0:
            raise ValueError("flush_interval must be >= 0")
        if self.lock_timeout <= 0:
            raise ValueError("lock_timeout must be > 0")
        object.__setattr__(self, "directory", Path(self.directory))
        object.__setattr__(self, "processors", tuple(self.processors))
        object.__setattr__(self, "sinks", tuple(self.sinks))

    @property
    def path(self) -> Path:
        return self.directory / f"{self.name}.jsonl"

    @property
    def lock_path(self) -> Path:
        return self.path.with_suffix(f"{self.path.suffix}.lock")


class AsyncJSONLogger:
    def __init__(self, config: LoggerConfig):
        self._config = config
        self._path = config.path.resolve()
        self._lock_path = config.lock_path.resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._level_number, self._level_name = _normalize_level(config.level)
        self._closed = False
        self._file_sink = JSONLFileSink(
            path=self._path,
            lock_path=self._lock_path,
            encoding=config.encoding,
            lock_timeout=config.lock_timeout,
        )
        self._reset_writer_state()
        with _ALL_LOGGERS_LOCK:
            _ALL_LOGGERS.add(self)
        self._start_writer()

    def _reset_writer_state(self) -> None:
        self._queue: queue.Queue[LogEvent | object] = queue.Queue(maxsize=self._config.queue_maxsize)
        self._state_lock = threading.Lock()
        # Held while the log file is open, so that a fork never copies a half-written batch.
        self._file_lock = threading.Lock()
        self._writer_error: BaseException | None = None
        self._writer_thread: threading.Thread | None = None

    def _start_writer(self) -> None:
        thread = threading.Thread(
            target=self._writer_loop,
            name=f"aiojson-log:{self._config.name}",
            daemon=True,
        )
        thread.start()
        self._writer_thread = thread

    def _writer_is_alive(self) -> bool:
        return self._writer_thread is not None and self._writer_thread.is_alive()

    @property
    def name(self) -> str:
        return self._config.name

    @property
    def path(self) -> Path:
        return self._path

    @property
    def config(self) -> LoggerConfig:
        return self._config

    async def __aenter__(self) -> "AsyncJSONLogger":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def log(
        self,
        level: int | str,
        message: Any,
        *,
        context: Mapping[str, Any] | None = None,
        exc_info: Any = None,
    ) -> None:
        level_number, level_name = _normalize_level(level)
        if level_number < self._level_number:
            return

        exception_info = _coerce_exc_info(exc_info)
        event = LogEvent(
            timestamp=_utc_timestamp(),
            logger=self._config.name,
            level=level_name,
            message=str(message),
            process_id=os.getpid(),
            thread_id=threading.get_ident(),
            context=_normalize_context(context),
            exception=_serialize_exception(exception_info),
            exc_info=exception_info,
        )
        await self._enqueue_record(self._apply_processors(event))

    async def debug(self, message: Any, *, context: Mapping[str, Any] | None = None) -> None:
        await self.log("DEBUG", message, context=context)

    async def info(self, message: Any, *, context: Mapping[str, Any] | None = None) -> None:
        await self.log("INFO", message, context=context)

    async def warning(self, message: Any, *, context: Mapping[str, Any] | None = None) -> None:
        await self.log("WARNING", message, context=context)

    async def error(self, message: Any, *, context: Mapping[str, Any] | None = None) -> None:
        await self.log("ERROR", message, context=context)

    async def critical(self, message: Any, *, context: Mapping[str, Any] | None = None) -> None:
        await self.log("CRITICAL", message, context=context)

    async def exception(
        self,
        message: Any,
        *,
        context: Mapping[str, Any] | None = None,
        exc_info: Any = None,
    ) -> None:
        exception_value = True if exc_info is None else exc_info
        await self.log("ERROR", message, context=context, exc_info=exception_value)

    async def aclose(self) -> None:
        writer_thread: threading.Thread | None = None

        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            writer_thread = self._writer_thread

        if writer_thread is not None and writer_thread.is_alive():
            await asyncio.to_thread(self._put_while_writer_alive, _STOP)
            await asyncio.to_thread(writer_thread.join)

        with _LOGGER_REGISTRY_LOCK:
            active = _LOGGER_REGISTRY.get(self._path)
            if active is self:
                _LOGGER_REGISTRY.pop(self._path, None)

        self._raise_if_writer_failed()

    async def _enqueue_record(self, event: LogEvent) -> None:
        self._raise_if_writer_failed()

        with self._state_lock:
            if self._closed:
                raise RuntimeError("logger is closed")
            if self._writer_thread is None:
                # First record since a fork: the parent's writer thread does not exist in this process.
                self._start_writer()

        try:
            self._queue.put_nowait(event)
        except queue.Full:
            if not await asyncio.to_thread(self._put_while_writer_alive, event):
                self._raise_if_writer_failed()
                raise RuntimeError("writer thread has stopped")

        self._raise_if_writer_failed()

    def _put_while_writer_alive(self, item: LogEvent | object) -> bool:
        """Block until item is queued, or return False once no writer is left to make room for it."""
        while self._writer_is_alive():
            try:
                self._queue.put(item, timeout=_WRITER_CHECK_INTERVAL)
                return True
            except queue.Full:
                continue
        return False

    def _close_at_exit(self, deadline: float) -> str | None:
        """Write what is still queued, and return a description of the problem if that fails."""
        with self._state_lock:
            if self._closed:
                return None
            self._closed = True
            writer_thread = self._writer_thread

        if writer_thread is None:
            return None

        try:
            self._queue.put(_STOP, timeout=max(0.0, deadline - time.monotonic()))
        except queue.Full:
            pass
        writer_thread.join(timeout=max(0.0, deadline - time.monotonic()))

        if self._writer_error is not None:
            return f"writer thread failed: {self._writer_error!r}"
        if writer_thread.is_alive():
            return "timed out while writing queued records"
        return None

    def _writer_loop(self) -> None:
        try:
            while True:
                try:
                    item = self._queue.get(timeout=self._config.flush_interval)
                except queue.Empty:
                    if self._closed:
                        return
                    continue

                if item is _STOP:
                    return

                batch = [item]
                stop_requested = False

                while len(batch) < self._config.batch_size:
                    try:
                        next_item = self._queue.get_nowait()
                    except queue.Empty:
                        break

                    if next_item is _STOP:
                        stop_requested = True
                        break
                    batch.append(next_item)

                self._emit_batch(batch)

                if stop_requested:
                    return
        except BaseException as exc:  # pragma: no cover - exercised through call sites
            self._writer_error = exc

    def _apply_processors(self, event: LogEvent) -> LogEvent:
        current = event
        for processor in self._config.processors:
            current = _run_processor(processor, current)
        return current

    def _emit_batch(self, batch: list[LogEvent | object]) -> None:
        events = [event for event in batch if event is not _STOP]
        if not events:
            return

        with self._file_lock:
            self._file_sink.emit_batch(events)

        for sink in self._config.sinks:
            try:
                sink.emit_batch(events)
            except BaseException as exc:
                if self._config.on_sink_error is not None:
                    self._config.on_sink_error(sink, events, exc)
                if self._config.raise_on_sink_error:
                    raise

    def _raise_if_writer_failed(self) -> None:
        if self._writer_error is not None:
            raise RuntimeError("writer thread failed") from self._writer_error


def get_logger(
    name: str,
    *,
    directory: str | os.PathLike[str] = "logs",
    level: int | str = "INFO",
    queue_maxsize: int = 0,
    batch_size: int = 100,
    flush_interval: float = 0.1,
    encoding: str = "utf-8",
    lock_timeout: float = 5.0,
    processors: Sequence[RecordProcessorLike] = (),
    sinks: Sequence[Sink] = (),
    on_sink_error: SinkErrorHandler | None = None,
    raise_on_sink_error: bool = False,
) -> AsyncJSONLogger:
    config = LoggerConfig(
        name=name,
        directory=Path(directory),
        level=level,
        queue_maxsize=queue_maxsize,
        batch_size=batch_size,
        flush_interval=flush_interval,
        encoding=encoding,
        lock_timeout=lock_timeout,
        processors=tuple(processors),
        sinks=tuple(sinks),
        on_sink_error=on_sink_error,
        raise_on_sink_error=raise_on_sink_error,
    )
    resolved_path = config.path.resolve()

    with _LOGGER_REGISTRY_LOCK:
        existing = _LOGGER_REGISTRY.get(resolved_path)
        if existing is not None:
            if existing._closed:
                if existing._writer_is_alive():
                    raise RuntimeError("logger is closing; wait for aclose() to finish before requesting it again")
                _LOGGER_REGISTRY.pop(resolved_path, None)
                existing = None
        if existing is not None:
            if existing.config != config:
                raise ValueError(
                    "get_logger() was called with different settings for an existing log file. "
                    f"existing={asdict(existing.config)!r}, new={asdict(config)!r}"
                )
            return existing

        logger = AsyncJSONLogger(config)
        _LOGGER_REGISTRY[resolved_path] = logger
        return logger


def _flush_all_at_exit() -> None:
    """Write records from loggers that were never closed. The time limit is shared by all loggers."""
    with _ALL_LOGGERS_LOCK:
        loggers = list(_ALL_LOGGERS)

    deadline = time.monotonic() + _EXIT_FLUSH_TIMEOUT
    for logger in loggers:
        problem = logger._close_at_exit(deadline)
        if problem is not None and sys.stderr is not None:
            print(f"aiojson-log: records for {logger.path} may be lost at exit: {problem}", file=sys.stderr)


def _install_exit_hooks(_: Any = None) -> None:
    atexit.register(_flush_all_at_exit)
    if parent_process() is not None:
        # Before Python 3.14, multiprocessing children skip atexit and only run these finalizers.
        mp_util.Finalize(None, _flush_all_at_exit, exitpriority=0)


# multiprocessing clears both kinds of hook when a child starts, then calls this to restore them.
_install_exit_hooks()
mp_util.register_after_fork(_install_exit_hooks, _install_exit_hooks)


# Loggers whose file lock is held for the fork in progress. Guarded by _ALL_LOGGERS_LOCK.
_FORKING_LOGGERS: list[AsyncJSONLogger] = []


def _before_fork() -> None:
    _LOGGER_REGISTRY_LOCK.acquire()
    _ALL_LOGGERS_LOCK.acquire()
    for logger in list(_ALL_LOGGERS):
        logger._file_lock.acquire()
        _FORKING_LOGGERS.append(logger)


def _after_fork_in_parent() -> None:
    while _FORKING_LOGGERS:
        _FORKING_LOGGERS.pop()._file_lock.release()
    _ALL_LOGGERS_LOCK.release()
    _LOGGER_REGISTRY_LOCK.release()


def _after_fork_in_child() -> None:
    # Only the forking thread exists here. Queued records are dropped because the parent still writes
    # them, and locks are replaced because their owners may be gone.
    global _ALL_LOGGERS_LOCK, _LOGGER_REGISTRY_LOCK

    while _FORKING_LOGGERS:
        _FORKING_LOGGERS.pop()._reset_writer_state()
    _ALL_LOGGERS_LOCK = threading.Lock()
    _LOGGER_REGISTRY_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork, after_in_parent=_after_fork_in_parent, after_in_child=_after_fork_in_child
    )
