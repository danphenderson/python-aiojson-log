import asyncio
import os

from aiojson_log import LogEvent, get_logger


def configure_sentry():
    try:
        import sentry_sdk
    except ImportError as exc:
        raise SystemExit(
            "Install sentry-sdk to run this example: "
            "python -m pip install sentry-sdk"
        ) from exc

    sentry_sdk.init(
        dsn=os.getenv("SENTRY_DSN", "https://examplePublicKey@o0.ingest.sentry.io/0"),
        environment="development",
        release="aiojson-log-example@0.2.0",
        traces_sample_rate=0.0,
    )
    return sentry_sdk


class SentryEventIdProcessor:
    def __init__(self, sentry_sdk) -> None:
        self._sentry_sdk = sentry_sdk

    def process(self, event: LogEvent) -> LogEvent:
        if event.level not in {"ERROR", "CRITICAL"}:
            return event

        with self._sentry_sdk.push_scope() as scope:
            scope.set_tag("service", "billing")
            scope.set_context("aiojson_log", event.to_dict())
            if event.exc_info is not None and event.exc_info[1] is not None:
                event_id = self._sentry_sdk.capture_exception(event.exc_info[1])
            else:
                event_id = self._sentry_sdk.capture_message(
                    event.message,
                    level=event.level.lower(),
                )

        event.context["sentry_event_id"] = event_id
        return event


async def process_invoice(sentry_sdk) -> None:
    processor = SentryEventIdProcessor(sentry_sdk)

    # This integration uses a processor on purpose so the Sentry event ID is
    # available before the file sink serializes the NDJSON record.
    async with get_logger("billing-with-sentry", processors=(processor,)) as logger:
        try:
            raise RuntimeError("card processor timeout")
        except RuntimeError:
            await logger.exception(
                "charge failed",
                context={
                    "customer_id": "cust-123",
                    "invoice_id": "inv-9001",
                    "retryable": True,
                },
            )


async def main() -> None:
    sentry_sdk = configure_sentry()
    await process_invoice(sentry_sdk)


if __name__ == "__main__":
    asyncio.run(main())
