#!/usr/bin/env python3
"""
Sync example for Moy Nalog API client.

Usage:
    export NALOG_USERNAME=your_inn
    export NALOG_PASSWORD=your_password
    python examples/sync_example.py
"""

import os
from decimal import Decimal

from moy_nalog import CancelReason, MoyNalogClientSync, MoyNalogError, ReceiptCreationUnknownError


def main():
    username = os.getenv("NALOG_USERNAME")
    password = os.getenv("NALOG_PASSWORD")

    if not username or not password:
        print("Set NALOG_USERNAME and NALOG_PASSWORD environment variables")
        return

    with MoyNalogClientSync() as client:
        client.auth_by_password(username, password)

        print("Creating a real receipt and cancelling it.")
        receipt = client.create_receipt(name="Test service (sync)", amount=Decimal("1.00"))
        client.cancel_receipt(receipt.uuid, reason=CancelReason.MISTAKE)
        print("Test receipt cancelled.")


if __name__ == "__main__":
    try:
        main()
    except ReceiptCreationUnknownError:
        raise SystemExit("Receipt creation is unconfirmed. Check your tax account before retrying.") from None
    except (MoyNalogError, ValueError) as e:
        raise SystemExit(f"{type(e).__name__}. Check your tax account for active test receipts.") from None
