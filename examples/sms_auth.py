#!/usr/bin/env python3
"""
SMS authentication example.

Usage:
    python examples/sms_auth.py
"""

import asyncio
from decimal import Decimal
from getpass import getpass

from moy_nalog import (
    CancelReason,
    MoyNalogClient,
    MoyNalogError,
    ReceiptCreationUnknownError,
    SMSError,
)


async def main():
    async with MoyNalogClient() as client:
        # Get phone number
        phone = getpass("Enter your phone number starting with 7: ").strip()
        if not phone:
            print("Phone required")
            return

        # Request SMS
        print("Requesting an SMS code.")
        try:
            challenge = await client.request_sms_code(phone)
            print(f"SMS sent! Code valid for {challenge.expire_in} seconds")
        except SMSError as e:
            print(type(e).__name__)
            return

        # Get code
        code = getpass("Enter code from SMS: ").strip()
        if not code:
            print("Code required")
            return

        # Verify
        print("Verifying...")
        try:
            await client.auth_by_sms(phone, challenge.challenge_token, code)
        except SMSError as e:
            print(type(e).__name__)
            return

        # Create test receipt
        print("Creating a real receipt and cancelling it.")
        receipt = await client.create_receipt("SMS auth test", Decimal("1.00"))
        await client.cancel_receipt(receipt.uuid, CancelReason.MISTAKE)
        print("Test receipt cancelled")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ReceiptCreationUnknownError:
        raise SystemExit("Receipt creation is unconfirmed. Check your tax account before retrying.") from None
    except (MoyNalogError, ValueError) as e:
        raise SystemExit(f"{type(e).__name__}. Check your tax account for active test receipts.") from None
