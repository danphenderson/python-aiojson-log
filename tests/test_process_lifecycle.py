"""Records must survive interpreter exit and forks, even when nobody calls aclose()."""

import json
import multiprocessing as mp
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")


def _run_script(tmp_path: Path, source: str, *args: str) -> tuple[subprocess.CompletedProcess, Counter]:
    """Run source in its own interpreter and count the messages it logged to logs/app.jsonl."""
    script = tmp_path / "script.py"
    script.write_text(source, encoding="utf-8")
    python_path = os.pathsep.join(filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "PYTHONPATH": python_path}
    result = subprocess.run(
        [sys.executable, str(script), *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    log_path = tmp_path / "logs" / "app.jsonl"
    lines = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return result, Counter(json.loads(line)["message"] for line in lines)


@pytest.mark.parametrize("ending", ["return", "raise", "sys.exit"])
def test_exit_without_aclose_keeps_queued_records(tmp_path: Path, ending: str) -> None:
    source = """
import asyncio, sys
from aiojson_log import get_logger

async def main():
    logger = get_logger("app")
    for index in range(2000):
        await logger.info(f"record {index}")
    if sys.argv[1] == "raise":
        raise ValueError("app crashed")
    if sys.argv[1] == "sys.exit":
        sys.exit(0)

asyncio.run(main())
"""
    result, messages = _run_script(tmp_path, source, ending)

    assert result.returncode == (1 if ending == "raise" else 0), result.stderr
    assert messages == Counter(f"record {index}" for index in range(2000))


def test_stuck_sink_does_not_block_exit_forever(tmp_path: Path) -> None:
    source = """
import asyncio, threading
import aiojson_log.log as log

log._EXIT_FLUSH_TIMEOUT = 0.2

class StuckSink:
    def emit_batch(self, events):
        threading.Event().wait()

asyncio.run(log.get_logger("app", sinks=(StuckSink(),)).info("stuck"))
"""
    result, _ = _run_script(tmp_path, source)

    assert result.returncode == 0, result.stderr
    assert "aiojson-log" in result.stderr
    assert "app" in result.stderr


@needs_fork
def test_forked_child_logs_without_repeating_parent_records(tmp_path: Path) -> None:
    source = """
import asyncio, os, sys
from aiojson_log import get_logger

logger = get_logger("app")

async def burst(prefix):
    for index in range(500):
        await logger.info(f"{prefix} {index}")

asyncio.run(burst("before"))
pid = os.fork()
if pid == 0:
    asyncio.run(burst("child"))
    sys.exit(0)
asyncio.run(burst("parent"))
_, status = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(status))
"""
    result, messages = _run_script(tmp_path, source)

    assert result.returncode == 0, result.stderr
    assert messages == Counter(f"{prefix} {index}" for prefix in ("before", "child", "parent") for index in range(500))


@needs_fork
def test_forking_while_the_writer_is_busy_keeps_the_file_intact(tmp_path: Path) -> None:
    source = """
import asyncio, os, sys, threading
from aiojson_log import get_logger

logger = get_logger("app", batch_size=20)

async def burst(prefix, count):
    for index in range(count):
        await logger.info(f"{prefix} {index}", context={"padding": "x" * 2000})

busy = threading.Thread(target=lambda: asyncio.run(burst("parent", 3000)))
busy.start()
failed = 0
for child in range(20):
    pid = os.fork()
    if pid == 0:
        asyncio.run(burst(f"child-{child}", 5))
        asyncio.run(logger.aclose())
        os._exit(0)
    failed |= os.waitpid(pid, 0)[1]
busy.join()
sys.exit(1 if failed else 0)
"""
    result, messages = _run_script(tmp_path, source)

    assert result.returncode == 0, result.stderr
    expected = Counter(f"parent {index}" for index in range(3000))
    expected.update(f"child-{child} {index}" for child in range(20) for index in range(5))
    assert messages == expected


@needs_fork
def test_fork_waits_for_the_batch_being_written(tmp_path: Path) -> None:
    source = """
import asyncio, os, sys, threading, time
import aiojson_log.log as log

writing = threading.Event()
original = log.JSONLFileSink.emit_batch

def slow_emit(self, events):
    writing.set()
    time.sleep(0.3)
    original(self, events)
    writing.clear()

log.JSONLFileSink.emit_batch = slow_emit
logger = log.get_logger("app")
asyncio.run(logger.info("parent"))
assert writing.wait(5)
pid = os.fork()
if pid == 0:
    os._exit(1 if writing.is_set() else 0)
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
"""
    result, messages = _run_script(tmp_path, source)

    assert result.returncode == 0, "forked while the log file was being written"
    assert messages == Counter(["parent"])


@pytest.mark.parametrize("method", mp.get_all_start_methods())
@pytest.mark.parametrize("created", ["import-time", "in-worker"])
def test_multiprocessing_worker_exit_keeps_queued_records(tmp_path: Path, method: str, created: str) -> None:
    source = """
import asyncio, multiprocessing as mp, sys

if sys.argv[2] == "import-time":
    from aiojson_log import get_logger
    get_logger("app")

async def burst(worker):
    from aiojson_log import get_logger
    logger = get_logger("app")
    for index in range(500):
        await logger.info(f"worker-{worker} {index}")

def work(worker):
    asyncio.run(burst(worker))

if __name__ == "__main__":
    ctx = mp.get_context(sys.argv[1])
    workers = [ctx.Process(target=work, args=(worker,)) for worker in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    sys.exit(max(abs(worker.exitcode) for worker in workers))
"""
    result, messages = _run_script(tmp_path, source, method, created)

    assert result.returncode == 0, result.stderr
    assert messages == Counter(f"worker-{worker} {index}" for worker in range(2) for index in range(500))
