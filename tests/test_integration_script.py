"""Offline tests for the interactive integration-test runner."""

import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from examples import async_example
from moy_nalog import MoyNalogClient, ReceiptCreationUnknownError
from scripts.integration_test import IntegrationTest


async def test_full_mode_attempts_cleanup_after_unexpected_failure(tmp_path):
    runner = IntegrationTest(tmp_path)
    runner.test_authentication = AsyncMock(return_value=True)
    runner.test_user_profile = AsyncMock(return_value=True)
    runner.test_simple_receipt = AsyncMock(side_effect=RuntimeError("boom"))
    runner.test_cancel_receipts = AsyncMock(return_value=True)

    with pytest.raises(RuntimeError, match="boom"):
        await runner.run(
            auth_method="password",
            username="123456789012",
            password="password",
            test_mode="full",
        )

    runner.test_cancel_receipts.assert_awaited_once()


async def test_unknown_creation_stops_full_run_and_hides_error(tmp_path, monkeypatch):
    runner = IntegrationTest(tmp_path / "run")
    runner.test_sms_authentication = AsyncMock(return_value=True)
    runner.test_user_profile = AsyncMock(return_value=True)
    runner.test_receipt_with_individual_client = AsyncMock()
    monkeypatch.setattr(
        MoyNalogClient, "create_receipt", AsyncMock(return_value=SimpleNamespace(uuid="first"))
    )
    unknown = ReceiptCreationUnknownError("private response", payload={})
    monkeypatch.setattr(MoyNalogClient, "create_receipt_multi", AsyncMock(side_effect=unknown))
    cancel = AsyncMock()
    monkeypatch.setattr(MoyNalogClient, "cancel_receipt", cancel)

    assert not await runner.run(auth_method="sms", test_mode="full", proxy="http://user:private@host")
    runner.test_receipt_with_individual_client.assert_not_awaited()
    cancel.assert_awaited_once()
    assert cancel.await_args.args == ("first",)
    if os.name == "posix":
        assert stat.S_IMODE(runner.output_dir.stat().st_mode) == 0o700
    for path in runner.output_dir.iterdir():
        if path.is_file():
            assert "private" not in path.read_text()
            if os.name == "posix":
                assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("print_content", [None, b"page"])
async def test_download_requires_both_formats_and_private_files(tmp_path, print_content):
    runner = IntegrationTest(tmp_path)
    client = AsyncMock()
    client.download_receipt_raw.side_effect = [b"{}", print_content]
    assert await runner.download_receipt(client, "first") is bool(print_content)
    assert client.download_receipt_raw.await_args_list == [call("first", "json"), call("first", "print")]
    assert (runner.receipts_dir / "first.json").read_bytes() == b"{}"
    if os.name == "posix":
        assert stat.S_IMODE(runner.receipts_dir.stat().st_mode) == 0o700
        for path in runner.receipts_dir.iterdir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_async_example_checks_owner_and_cleans_up_after_failure(monkeypatch):
    monkeypatch.setenv("NALOG_USERNAME", "requested")
    monkeypatch.setenv("NALOG_PASSWORD", "unused")
    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr(async_example, "MoyNalogClient", lambda **kwargs: client)
    client.is_authenticated = True
    client.inn = "other"
    with pytest.raises(SystemExit, match="NALOG_USERNAME"):
        await async_example.main()
    client.create_receipt.assert_not_awaited()

    client.is_authenticated = False
    client.auth_by_password.return_value.inn = "requested"
    client.create_receipt.return_value.uuid = "first"
    client.create_receipt_multi.side_effect = RuntimeError("stop")
    with pytest.raises(RuntimeError, match="stop"):
        await async_example.main()
    client.get_user_profile.assert_not_awaited()
    client.cancel_receipt.assert_awaited_once_with("first", async_example.CancelReason.MISTAKE)
