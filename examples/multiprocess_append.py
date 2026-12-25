import asyncio
from multiprocessing import Process

from aiojson_log import get_logger


async def write_logs(worker_id: int) -> None:
    async with get_logger("shared-workers") as logger:
        for sequence in range(3):
            await logger.info(
                "worker event",
                context={"worker_id": worker_id, "sequence": sequence},
            )


def worker_main(worker_id: int) -> None:
    asyncio.run(write_logs(worker_id))


def main() -> None:
    processes = [Process(target=worker_main, args=(worker_id,)) for worker_id in range(3)]
    for process in processes:
        process.start()
    for process in processes:
        process.join()


if __name__ == "__main__":
    main()
