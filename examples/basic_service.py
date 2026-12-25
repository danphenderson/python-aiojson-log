import asyncio

from aiojson_log import LogEvent, get_logger


class ServiceContextProcessor:
    def __init__(self, service: str, version: str, environment: str) -> None:
        self._service = service
        self._version = version
        self._environment = environment

    def process(self, event: LogEvent) -> LogEvent:
        event.context.setdefault("service", self._service)
        event.context.setdefault("version", self._version)
        event.context.setdefault("environment", self._environment)
        return event


async def handle_request(logger, request_id: str) -> None:
    await logger.info(
        "request accepted",
        context={"request_id": request_id, "component": "api"},
    )
    await asyncio.sleep(0.05)
    await logger.info(
        "request completed",
        context={"request_id": request_id, "status": 200},
    )


async def main() -> None:
    processor = ServiceContextProcessor(
        service="payments",
        version="2026.03",
        environment="development",
    )

    async with get_logger("service", processors=(processor,)) as logger:
        await logger.info("service booted")
        await asyncio.gather(
            handle_request(logger, "req-001"),
            handle_request(logger, "req-002"),
        )


if __name__ == "__main__":
    asyncio.run(main())
