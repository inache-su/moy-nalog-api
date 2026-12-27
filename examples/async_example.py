#!/usr/bin/env python3
"""
Async example for Moy Nalog API client.

Usage:
    export NALOG_USERNAME=your_inn
    export NALOG_PASSWORD=your_password
    python examples/async_example.py
"""

import asyncio
import os
from contextlib import AsyncExitStack
from decimal import Decimal

from moy_nalog import (
    CancelReason,
    Client,
    IncomeType,
    MoyNalogClient,
    MoyNalogError,
    ReceiptCreationUnknownError,
    ServiceItem,
)


async def main():
    username = os.getenv("NALOG_USERNAME")
    password = os.getenv("NALOG_PASSWORD")

    if not username or not password:
        print("Set NALOG_USERNAME and NALOG_PASSWORD environment variables")
        return

    async with MoyNalogClient(
        session_file="session.json",  # Enable session persistence
        max_retries=3,
    ) as client:

        if client.is_authenticated:
            if client.inn != username.strip():
                raise SystemExit("The account differs from NALOG_USERNAME. Check session.json.")
            await client.get_user_profile()
        else:
            await client.auth_by_password(username, password)

        async with AsyncExitStack() as cleanup:
            print("Creating three real receipts and cancelling them on exit.")
            receipt = await client.create_receipt(name="Test service", amount=Decimal("1.00"))
            cleanup.push_async_callback(client.cancel_receipt, receipt.uuid, CancelReason.MISTAKE)

            items = [
                ServiceItem(name="Service A", amount=Decimal("1.50"), quantity=2),
                ServiceItem(name="Service B", amount=Decimal("0.50"), quantity=1),
            ]
            receipt = await client.create_receipt_multi(items)
            cleanup.push_async_callback(client.cancel_receipt, receipt.uuid, CancelReason.MISTAKE)

            client_info = Client(
                income_type=IncomeType.INDIVIDUAL,
                display_name="Test Customer",
            )
            receipt = await client.create_receipt(
                name="Service with client",
                amount=Decimal("1.00"),
                client=client_info,
            )
            cleanup.push_async_callback(client.cancel_receipt, receipt.uuid, CancelReason.MISTAKE)

            incomes = await client.get_incomes(limit=5)
            print(f"Found {len(incomes.items)} recent receipts.")

        print("Test receipts cancelled.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ReceiptCreationUnknownError:
        raise SystemExit("Receipt creation is unconfirmed. Check your tax account before retrying.") from None
    except (MoyNalogError, ValueError) as e:
        raise SystemExit(f"{type(e).__name__}. Check your tax account for active test receipts.") from None
