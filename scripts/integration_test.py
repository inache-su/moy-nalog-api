#!/usr/bin/env python3
"""
Interactive integration test for Moy Nalog API client.

This script can test the major client functionality:
- Password or SMS authentication (one method per run)
- Creating various types of receipts
- Downloading receipt files (JSON/printable HTML)
- Querying income list
- Canceling receipts
- Session persistence

The default mode only tests authentication and profile retrieval. Full mode
creates real receipts and attempts to cancel every created receipt during cleanup.
A detailed log file is generated.

Usage:
    python scripts/integration_test.py
"""

import asyncio
import getpass
import json
import logging
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from moy_nalog import (
    AuthenticationError,
    CancelReason,
    Client,
    IncomeType,
    MoyNalogClient,
    PaymentType,
    ReceiptCreationUnknownError,
    ReceiptError,
    ServiceItem,
    SMSError,
)


def _write_private(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(content)


class IntegrationTest:
    """Interactive integration test runner."""

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        self.receipts_dir = output_dir / "receipts"
        self.receipts_dir.mkdir(mode=0o700, exist_ok=True)

        self.log_file = output_dir / f"test_log_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.log"
        self.created_receipts: list[str] = []
        self.test_results: list[dict] = []

        self._setup_logging()

    def _setup_logging(self) -> None:
        """Configure logging to file and console."""
        self.logger = logging.getLogger("integration_test")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False

        # getLogger returns the same logger per name, so drop handlers left by a
        # previous run before adding new ones to avoid duplicated output.
        for handler in self.logger.handlers[:]:
            self.logger.removeHandler(handler)
            handler.close()

        # File handler - detailed
        self.log_file.touch(mode=0o600, exist_ok=False)
        file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        file_handler.setFormatter(file_formatter)

        # Console handler - info only
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter("%(message)s")
        console_handler.setFormatter(console_formatter)

        self.logger.addHandler(file_handler)
        self.logger.addHandler(console_handler)

    def log_test(self, name: str, success: bool, details: str = "") -> None:
        """Log test result."""
        self.test_results.append({
            "name": name,
            "success": success,
            "details": details,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        if success:
            self.logger.info(f"[PASS] {name}")
        else:
            self.logger.error(f"[FAIL] {name}: {details}")

        if details and success:
            self.logger.debug(f"       Details: {details}")

    async def download_receipt(self, client: MoyNalogClient, receipt_uuid: str) -> bool:
        """Download receipt in JSON and printable formats using public API."""
        try:
            for fmt, extension in (("json", "json"), ("print", "html")):
                content = await client.download_receipt_raw(receipt_uuid, fmt)
                if not content:
                    return False
                _write_private(self.receipts_dir / f"{receipt_uuid}.{extension}", content)
            return True
        except Exception as e:
            self.logger.warning("Receipt download failed (%s)", type(e).__name__)
            return False

    async def test_authentication(self, client: MoyNalogClient, username: str, password: str) -> bool:
        """Test password authentication."""
        self.logger.info("\n" + "=" * 60)
        self.logger.info("TEST: Password Authentication")
        self.logger.info("=" * 60)

        try:
            profile = await client.auth_by_password(username, password)

            success = profile.inn == username.strip()
            self.log_test("Password authentication", success, "" if success else "Account mismatch")
            return success
        except AuthenticationError as e:
            self.log_test("Password authentication", False, type(e).__name__)
            return False

    async def test_sms_authentication(self, client: MoyNalogClient, phone: str) -> bool:
        """Test SMS authentication (interactive)."""
        self.logger.info("\n" + "=" * 60)
        self.logger.info("TEST: SMS Authentication")
        self.logger.info("=" * 60)

        try:
            # Step 1: Request SMS code
            self.logger.info("Requesting an SMS code.")
            challenge = await client.request_sms_code(phone)

            self.log_test(
                "SMS code request",
                True,
                f"Code valid for {challenge.expire_in} seconds"
            )

            self.logger.info(f"  SMS sent! Code expires in {challenge.expire_in} seconds")

            # Step 2: Get code from user
            print("\n" + "-" * 40)
            code = getpass.getpass("Enter SMS code: ").strip()

            if not code:
                self.log_test("SMS authentication", False, "No code entered")
                return False

            # Step 3: Verify code
            self.logger.info("Verifying SMS code...")
            await client.auth_by_sms(phone, challenge.challenge_token, code)
            self.log_test("SMS authentication", True)
            return True

        except (SMSError, AuthenticationError) as e:
            self.log_test("SMS authentication", False, type(e).__name__)
            return False

    async def test_user_profile(self, client: MoyNalogClient) -> bool:
        """Test getting user profile."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Get User Profile")

        try:
            expected_inn = client.inn
            profile = await client.get_user_profile()
            success = profile.inn == expected_inn
            self.log_test("Get user profile", success, "" if success else "Account mismatch")
            return success

        except Exception as e:
            self.log_test("Get user profile", False, type(e).__name__)
            return False

    async def test_simple_receipt(self, client: MoyNalogClient) -> bool:
        """Test creating a simple receipt."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Simple Receipt (1 item, cash)")

        try:
            receipt = await client.create_receipt(
                name="Integration test - simple receipt",
                amount=Decimal("1.00"),
            )

            self.created_receipts.append(receipt.uuid)
            self.log_test("Simple receipt creation", True)
            return True

        except ReceiptCreationUnknownError:
            raise
        except ReceiptError as e:
            self.log_test("Simple receipt creation", False, type(e).__name__)
            return False

    async def test_multi_item_receipt(self, client: MoyNalogClient) -> bool:
        """Test creating a receipt with multiple items."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Multi-item Receipt (3 items)")

        try:
            items = [
                ServiceItem(name="Service A - consulting", amount=Decimal("1.50"), quantity=2),
                ServiceItem(name="Service B - development", amount=Decimal("2.00"), quantity=1),
                ServiceItem(name="Service C - support", amount=Decimal("0.50"), quantity=3),
            ]

            receipt = await client.create_receipt_multi(items)

            self.created_receipts.append(receipt.uuid)
            expected_total = Decimal("1.50") * 2 + Decimal("2.00") + Decimal("0.50") * 3
            success = receipt.total_amount == expected_total
            self.log_test("Multi-item receipt creation", success, "" if success else "Incorrect total")
            return success

        except ReceiptCreationUnknownError:
            raise
        except ReceiptError as e:
            self.log_test("Multi-item receipt creation", False, type(e).__name__)
            return False

    async def test_receipt_with_individual_client(self, client: MoyNalogClient) -> bool:
        """Test receipt with individual client info."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Receipt with Individual Client")

        try:
            client_info = Client(
                income_type=IncomeType.INDIVIDUAL,
                display_name="Test Individual Client",
                contact_phone="+79001234567",
            )

            receipt = await client.create_receipt(
                name="Service for individual",
                amount=Decimal("1.00"),
                client=client_info,
            )

            self.created_receipts.append(receipt.uuid)
            self.log_test("Receipt with individual client", True)
            return True

        except ReceiptCreationUnknownError:
            raise
        except ReceiptError as e:
            self.log_test("Receipt with individual client", False, type(e).__name__)
            return False

    async def test_receipt_with_legal_entity(self, client: MoyNalogClient) -> bool:
        """Test receipt with legal entity client info."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Receipt with Legal Entity Client")

        try:
            client_info = Client(
                income_type=IncomeType.LEGAL_ENTITY,
                display_name="OOO Test Company",
                inn="7707083893",  # Sberbank INN for testing
            )

            receipt = await client.create_receipt(
                name="Service for legal entity",
                amount=Decimal("1.00"),
                client=client_info,
            )

            self.created_receipts.append(receipt.uuid)
            self.log_test("Receipt with legal entity client", True)
            return True

        except ReceiptCreationUnknownError:
            raise
        except ReceiptError as e:
            self.log_test("Receipt with legal entity client", False, type(e).__name__)
            return False

    async def test_receipt_bank_transfer(self, client: MoyNalogClient) -> bool:
        """Test receipt with bank transfer payment type (requires legal entity client)."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Receipt with Bank Transfer")

        try:
            # Bank transfer requires a legal entity client
            client_info = Client(
                income_type=IncomeType.LEGAL_ENTITY,
                display_name="OOO Bank Transfer Test",
                inn="7707083893",
            )

            receipt = await client.create_receipt(
                name="Service paid by bank transfer",
                amount=Decimal("1.00"),
                client=client_info,
                payment_type=PaymentType.WIRE,
            )

            self.created_receipts.append(receipt.uuid)
            self.log_test("Receipt with bank transfer", True)
            return True

        except ReceiptCreationUnknownError:
            raise
        except ReceiptError as e:
            self.log_test("Receipt with bank transfer", False, type(e).__name__)
            return False

    async def test_get_incomes(self, client: MoyNalogClient) -> bool:
        """Test getting income list."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Get Income List")

        try:
            incomes = await client.get_incomes(limit=10)

            self.log_test(
                "Get income list",
                True,
                f"Retrieved: {len(incomes.items)}, Has more: {incomes.has_more}"
            )

            self.logger.info(f"  Items retrieved: {len(incomes.items)}")
            self.logger.info(f"  Has more: {incomes.has_more}")

            return True

        except Exception as e:
            self.log_test("Get income list", False, type(e).__name__)
            return False

    async def test_get_receipt_data(self, client: MoyNalogClient) -> bool:
        """Test getting receipt data by UUID."""
        self.logger.info("\n" + "-" * 40)
        self.logger.info("TEST: Get Receipt Data")

        if not self.created_receipts:
            self.log_test("Get receipt data", False, "No receipts created")
            return False

        try:
            receipt_uuid = self.created_receipts[0]
            data = await client.get_receipt(receipt_uuid)

            success = bool(data)
            self.log_test("Get receipt data", success, "" if success else "Empty response")
            return success

        except Exception as e:
            self.log_test("Get receipt data", False, type(e).__name__)
            return False

    async def test_cancel_receipts(self, client: MoyNalogClient) -> bool:
        """Cancel all created test receipts."""
        self.logger.info("\n" + "=" * 60)
        self.logger.info("CLEANUP: Canceling All Test Receipts")
        self.logger.info("=" * 60)

        if not self.created_receipts:
            self.logger.info("No receipts to cancel")
            return True

        all_cancelled = True
        cancelled_count = 0

        for index, receipt_uuid in enumerate(self.created_receipts, 1):
            try:
                await client.cancel_receipt(
                    receipt_uuid,
                    reason=CancelReason.MISTAKE,
                )

                self.log_test(
                    f"Cancel receipt {index}",
                    True,
                    "Reason: MISTAKE"
                )
                cancelled_count += 1

            except Exception as e:
                self.log_test(
                    f"Cancel receipt {index}",
                    False,
                    type(e).__name__
                )
                all_cancelled = False

        self.logger.info(
            f"\nCleanup result: {cancelled_count}/{len(self.created_receipts)} receipts cancelled"
        )
        return all_cancelled

    async def test_session_persistence(self, session_file: Path, expected_inn: str) -> bool:
        """Check the session saved during password authentication."""
        async with MoyNalogClient(session_file=session_file) as restored:
            success = restored.is_authenticated and restored.inn == expected_inn
        self.log_test("Session persistence", success, "" if success else "Session restore failed")
        return success

    def generate_report(self) -> None:
        """Generate final test report."""
        self.logger.info("\n" + "=" * 60)
        self.logger.info("TEST REPORT")
        self.logger.info("=" * 60)

        passed = sum(1 for t in self.test_results if t["success"])
        failed = sum(1 for t in self.test_results if not t["success"])
        total = len(self.test_results)

        self.logger.info(f"\nTotal tests: {total}")
        self.logger.info(f"Passed: {passed}")
        self.logger.info(f"Failed: {failed}")
        self.logger.info(f"Success rate: {passed/total*100:.1f}%" if total > 0 else "N/A")

        if failed > 0:
            self.logger.info("\nFailed tests:")
            for test in self.test_results:
                if not test["success"]:
                    self.logger.info(f"  - {test['name']}: {test['details']}")

        print(f"\nReceipts directory: {self.receipts_dir}")
        print(f"Log file: {self.log_file}")

        # Save JSON report
        report_file = self.output_dir / f"test_report_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.json"
        report_data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total": total,
                "passed": passed,
                "failed": failed,
                "success_rate": passed/total if total > 0 else 0,
            },
            "tests": self.test_results,
            "created_receipts": self.created_receipts,
        }
        _write_private(report_file, json.dumps(report_data, indent=2, ensure_ascii=False).encode())
        print(f"JSON report: {report_file}")

    async def run(
        self,
        auth_method: str,
        username: str | None = None,
        password: str | None = None,
        phone: str | None = None,
        proxy: str | None = None,
        verify_ssl: bool = True,
        test_mode: str = "auth_only",
    ) -> bool:
        """Run integration tests.

        Args:
            auth_method: "password" or "sms"
            username: INN for password auth
            password: Password for password auth
            phone: Phone number for SMS auth
            proxy: Proxy URL (optional)
            verify_ssl: Verify SSL certificates (default: True)
            test_mode: "auth_only" or "full"
        """
        self.logger.info("=" * 60)
        self.logger.info("MOY NALOG API - INTEGRATION TEST")
        self.logger.info(f"Started at: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        self.logger.info(f"Test mode: {test_mode.upper()}")
        self.logger.info(f"Auth method: {auth_method.upper()}")
        if proxy:
            self.logger.info("Using a proxy.")
            self.logger.info(f"SSL verify: {verify_ssl}")
        self.logger.info("=" * 60)

        with TemporaryDirectory(dir=self.output_dir) as temp_dir:
            session_file = Path(temp_dir) / "session.json" if auth_method == "password" else None
            async with MoyNalogClient(
                proxy=proxy, verify_ssl=verify_ssl, session_file=session_file, strict_api_errors=True
            ) as client:
                auth_success = False
                if auth_method == "password":
                    auth_success = await self.test_authentication(client, username, password)
                elif auth_method == "sms":
                    auth_success = await self.test_sms_authentication(client, phone)

                if not auth_success or not await self.test_user_profile(client):
                    self.generate_report()
                    return False

                if test_mode == "full":
                    try:
                        await self.test_simple_receipt(client)
                        await self.test_multi_item_receipt(client)
                        await self.test_receipt_with_individual_client(client)
                        await self.test_receipt_with_legal_entity(client)
                        await self.test_receipt_bank_transfer(client)
                        if self.created_receipts:
                            downloaded = await self.download_receipt(client, self.created_receipts[0])
                            self.log_test("Download JSON and print", downloaded)
                        await self.test_get_incomes(client)
                        await self.test_get_receipt_data(client)
                    except ReceiptCreationUnknownError:
                        self.log_test(
                            "Receipt creation", False,
                            "Receipt creation is unconfirmed. Check your tax account before retrying.",
                        )
                    finally:
                        await self.test_cancel_receipts(client)

            if session_file:
                await self.test_session_persistence(session_file, username.strip())

        # Generate report
        self.generate_report()

        # Return overall success
        return all(t["success"] for t in self.test_results)


def get_proxy_choice() -> tuple[str | None, bool]:
    """Ask user if they want to use a proxy.

    Returns:
        Tuple of (proxy_url, verify_ssl)
    """
    print("\n" + "-" * 40)
    print("Proxy Configuration")
    print("-" * 40)

    while True:
        choice = input("Use proxy server? (y/n): ").strip().lower()
        if choice in ("y", "yes"):
            while True:
                print("\nSupported proxy formats:")
                print("  HTTP:   http://host:port")
                print("  HTTPS:  https://host:port")
                print("  SOCKS5: socks5://host:port")
                print("  SOCKS4: socks4://host:port")
                print("\nWith authentication:")
                print("  http://user:password@host:port")
                print("  socks5://user:password@host:port")
                print("\nNote: SOCKS support requires: pip install moy-nalog-api[socks]")
                print("-" * 40)

                proxy_url = getpass.getpass("Proxy URL (or empty to skip): ").strip()

                if not proxy_url:
                    print("Continuing without proxy.")
                    return None, True

                # Basic validation
                valid_prefixes = ("http://", "https://", "socks4://", "socks5://")
                if not proxy_url.lower().startswith(valid_prefixes):
                    print(f"\nWarning: Proxy URL should start with one of: {', '.join(valid_prefixes)}")
                    print("  1. Try again")
                    print("  2. Use this URL anyway")
                    print("  3. Continue without proxy")

                    while True:
                        retry_choice = input("Enter 1, 2, or 3: ").strip()
                        if retry_choice == "1":
                            break  # Re-enter proxy URL
                        elif retry_choice == "2":
                            # Ask about SSL verification
                            verify_ssl = get_ssl_verify_choice()
                            return proxy_url, verify_ssl
                        elif retry_choice == "3":
                            print("Continuing without proxy.")
                            return None, True
                        else:
                            print("Invalid choice. Please enter 1, 2, or 3.")
                    continue  # Go back to proxy URL input

                # Ask about SSL verification
                verify_ssl = get_ssl_verify_choice()
                return proxy_url, verify_ssl

        elif choice in ("n", "no", ""):
            return None, True
        else:
            print("Please enter 'y' or 'n'.")


def get_ssl_verify_choice() -> bool:
    """Ask user if they want to verify SSL certificates."""
    print("\n" + "-" * 40)
    print("Some proxy servers intercept SSL traffic and may cause")
    print("certificate verification errors.")
    print("-" * 40)

    while True:
        choice = input("Verify SSL certificates? (y/n) [default: y]: ").strip().lower()
        if choice in ("y", "yes", ""):
            return True
        elif choice in ("n", "no"):
            print("Warning: SSL verification disabled. Connection may be insecure.")
            return False
        else:
            print("Please enter 'y' or 'n'.")


def get_test_mode() -> str:
    """Ask user which test mode to run."""
    print("\n" + "-" * 40)
    print("Test Mode")
    print("-" * 40)
    print("  1. Auth only - test authentication and profile")
    print("  2. Full test - auth + create/cancel receipts")
    print("     WARNING: full mode creates real receipts in the tax account")
    print("-" * 40)

    while True:
        choice = input("Enter 1 or 2 [default: 1]: ").strip()
        if choice == "" or choice == "1":
            return "auth_only"
        elif choice == "2":
            return "full"
        else:
            print("Invalid choice. Please enter 1 or 2.")


def get_auth_choice() -> dict:
    """Get authentication method and credentials from user."""
    print("\n" + "=" * 60)
    print("MOY NALOG API - INTEGRATION TEST")
    print("=" * 60)
    print("\n" + "-" * 40)
    print("Choose authentication method:")
    print("  1. Password (INN + password from nalog.ru)")
    print("  2. SMS (phone number + code)")
    print("-" * 40)

    while True:
        choice = input("Enter 1 or 2: ").strip()
        if choice in ("1", "2"):
            break
        print("Invalid choice. Please enter 1 or 2.")

    if choice == "1":
        print("\n" + "-" * 40)
        print("Password Authentication")
        print("-" * 40)
        username = getpass.getpass("INN: ").strip()
        password = getpass.getpass("Password: ")

        if not username or not password:
            print("Error: INN and password are required")
            sys.exit(1)

        return {
            "auth_method": "password",
            "username": username,
            "password": password,
        }
    else:
        print("\n" + "-" * 40)
        print("SMS Authentication")
        print("-" * 40)
        print("Enter phone in format: 79001234567 (11 digits, starting with 7)")
        phone = getpass.getpass("Phone number: ").strip()

        # Clean phone number
        phone = "".join(c for c in phone if c.isdigit())

        if len(phone) != 11 or not phone.startswith("7"):
            print("Error: Phone must be 11 digits starting with 7 (e.g., 79001234567)")
            sys.exit(1)

        return {
            "auth_method": "sms",
            "phone": phone,
        }


def ask_another_test() -> bool:
    """Ask user if they want to run another test."""
    print("\n" + "-" * 40)
    while True:
        choice = input("Run another test? (y/n): ").strip().lower()
        if choice in ("y", "yes"):
            return True
        elif choice in ("n", "no", ""):
            return False
        else:
            print("Please enter 'y' or 'n'.")


async def run_single_test() -> bool:
    """Run a single test cycle. Returns True if successful."""
    # Get auth method and credentials
    auth_info = get_auth_choice()

    # Get test mode
    test_mode = get_test_mode()
    auth_info["test_mode"] = test_mode

    # Get proxy configuration
    proxy, verify_ssl = get_proxy_choice()
    if proxy:
        auth_info["proxy"] = proxy
    auth_info["verify_ssl"] = verify_ssl

    # Setup output directory
    output_dir = Path("test_output") / datetime.now().strftime("%Y%m%d_%H%M%S_%f")

    # Run tests
    test = IntegrationTest(output_dir)

    try:
        return await test.run(**auth_info)
    except Exception as e:
        test.log_test("Integration test", False, type(e).__name__)
        test.generate_report()
        return False


async def main() -> None:
    """Main entry point."""
    last_success = True

    try:
        while True:
            last_success = await run_single_test()

            if not ask_another_test():
                break

    except KeyboardInterrupt:
        print("\n\nTest interrupted by user")
        sys.exit(130)

    print("\nGoodbye!")
    sys.exit(0 if last_success else 1)


if __name__ == "__main__":
    asyncio.run(main())
