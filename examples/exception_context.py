import asyncio

from aiojson_log import get_logger


async def main() -> None:
    async with get_logger("billing") as logger:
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


if __name__ == "__main__":
    asyncio.run(main())
