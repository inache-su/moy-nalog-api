"""Tests for token handling, session storage, and error propagation."""

import asyncio
import json
import logging
import os
import stat
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event, get_ident
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError as ModelValidationError

from moy_nalog import (
    AuthenticationError,
    CancelReason,
    DuplicateReceiptError,
    InvalidCredentialsError,
    MoyNalogClient,
    MoyNalogClientSync,
    NetworkError,
    RateLimitError,
    ReceiptCreationUnknownError,
    ReceiptError,
    ServiceItem,
    ServiceUnavailableError,
    TokenExpiredError,
    ValidationError,
)
from moy_nalog.exceptions import MoyNalogError, SMSError, SMSRateLimitError
from moy_nalog.models import SessionData


class FakeResponse:
    def __init__(self, status_code: int, json_data: dict | None = None, content: bytes = b""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = json.dumps(self._json) if json_data is not None else ""
        self.content = content

    def json(self) -> dict:
        return self._json


def _future() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=1)


VALID_RECEIPT_UUID = "11111111-1111-1111-1111-111111111111"


def _attach_http(client: MoyNalogClient, **mock_kwargs) -> MagicMock:
    fake = MagicMock()
    fake.is_closed = False
    fake.aclose = AsyncMock()
    for name, value in mock_kwargs.items():
        setattr(fake, name, value)
    client._client = fake
    return fake


class TestSessionFilePermissions:
    async def test_close_skips_saved_state_and_failed_replace_preserves_it(self, tmp_path, monkeypatch):
        path = tmp_path / "session.json"
        client = MoyNalogClient(session_file=path)
        client.set_tokens("first", inn="account")
        await client._save_session_async()
        original = path.read_bytes()
        replace = MagicMock(side_effect=OSError("write failed"))
        monkeypatch.setattr(os, "replace", replace)
        await client.close()
        replace.assert_not_called()
        client.set_tokens("second", inn="account")
        await client.close()
        replace.assert_called_once()
        assert path.read_bytes() == original
        assert list(tmp_path.iterdir()) == [path]

    async def test_clear_during_background_write_discards_snapshot(self, tmp_path, monkeypatch):
        client = MoyNalogClient(session_file=tmp_path / "session.json")
        client.set_tokens("first", inn="account")
        started, proceed = Event(), Event()
        dump = SessionData.model_dump_json

        def paused_dump(session):
            started.set()
            assert proceed.wait(5)
            return dump(session)

        monkeypatch.setattr(SessionData, "model_dump_json", paused_dump)
        pending = asyncio.create_task(client._save_session_async())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            client.clear_session()
        finally:
            proceed.set()
            await pending
        assert not list(tmp_path.iterdir())

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
    def test_private_file_and_symlink_target_are_isolated(self, tmp_path):
        path = tmp_path / "session.json"
        link = tmp_path / "link"
        with MoyNalogClientSync(session_file=path) as client:
            client.set_tokens("first", inn="account")
        link.symlink_to(path)
        with MoyNalogClientSync(session_file=link) as client:
            assert not client.is_authenticated
            client.set_tokens("second", inn="other")
        assert MoyNalogClient(session_file=path).inn == "account"
        assert MoyNalogClient(session_file=link).inn == "other"
        path.chmod(0o644)
        assert not MoyNalogClient(session_file=path).is_authenticated

    def test_save_session_creates_owner_only_file(self, tmp_path):
        if os.name == "nt":
            pytest.skip("POSIX permission bits not meaningful on Windows")
        session_file = tmp_path / "session.json"
        client = MoyNalogClient(session_file=session_file)
        client.set_tokens("access", "refresh", "123456789012", expire_at=_future())

        client._save_session()

        mode = stat.S_IMODE(os.stat(session_file).st_mode)
        assert mode == 0o600

    def test_save_session_tightens_preexisting_world_readable_file(self, tmp_path):
        if os.name == "nt":
            pytest.skip("POSIX permission bits not meaningful on Windows")
        session_file = tmp_path / "session.json"
        session_file.write_text("{}", encoding="utf-8")
        os.chmod(session_file, 0o644)

        client = MoyNalogClient(session_file=session_file)
        client.set_tokens("access", "refresh", "123456789012", expire_at=_future())
        client._save_session()

        mode = stat.S_IMODE(os.stat(session_file).st_mode)
        assert mode == 0o600

    def test_save_session_roundtrips_through_load(self, tmp_path):
        session_file = tmp_path / "session.json"
        client = MoyNalogClient(session_file=session_file)
        client.set_tokens("access", "refresh", "123456789012", expire_at=_future())
        client._save_session()

        reloaded = MoyNalogClient(session_file=session_file)
        assert reloaded.access_token == "access"
        assert reloaded.refresh_token == "refresh"
        assert reloaded.inn == "123456789012"


class TestInnGuard:
    async def test_create_receipt_without_inn_raises(self):
        async with MoyNalogClient() as client:
            client.set_tokens(access_token="token")
            with pytest.raises(AuthenticationError):
                await client.create_receipt("Service", Decimal("100"))

    async def test_create_receipt_multi_without_inn_raises(self):
        from moy_nalog import ServiceItem

        async with MoyNalogClient() as client:
            client.set_tokens(access_token="token")
            item = ServiceItem(name="Service", amount=Decimal("100"))
            with pytest.raises(AuthenticationError):
                await client.create_receipt_multi([item])


class TestGetReceiptErrorHandling:
    async def test_reraises_rate_limit(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "r", "123456789012")
            client._request = AsyncMock(side_effect=RateLimitError("rate limited"))
            with pytest.raises(RateLimitError):
                await client.get_receipt(VALID_RECEIPT_UUID)

    async def test_reraises_token_expired(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "r", "123456789012")
            client._request = AsyncMock(side_effect=TokenExpiredError("expired"))
            with pytest.raises(TokenExpiredError):
                await client.get_receipt(VALID_RECEIPT_UUID)

    async def test_returns_none_on_404(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "r", "123456789012", expire_at=_future())
            _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(404, {"message": "Not found"})),
            )

            assert await client.get_receipt(VALID_RECEIPT_UUID) is None

    async def test_reraises_generic_api_error(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "r", "123456789012")
            client._request = AsyncMock(side_effect=MoyNalogError("server error"))

            with pytest.raises(MoyNalogError, match="server error"):
                await client.get_receipt(VALID_RECEIPT_UUID)


class TestReceiptUuidValidation:
    @pytest.mark.parametrize("value", ["", "   ", "abc123", "receipt-uuid"])
    def test_rejects_invalid_uuid(self, value):
        with pytest.raises(ValidationError, match="valid UUID"):
            MoyNalogClient._validate_receipt_uuid(value)

    def test_accepts_and_trims_valid_uuid(self):
        assert (
            MoyNalogClient._validate_receipt_uuid(f"  {VALID_RECEIPT_UUID}  ")
            == VALID_RECEIPT_UUID
        )


class TestAuthErrorClassification:
    async def test_account_mismatch_preserves_state(self):
        async with MoyNalogClient() as client:
            client.set_tokens("first", inn="original")
            client._request = AsyncMock(side_effect=[
                {"token": "second", "profile": {"inn": "other"}}, {"inn": "other"},
            ])
            with pytest.raises(AuthenticationError):
                await client.auth_by_password("original", "unused")
            with pytest.raises(AuthenticationError):
                await client.get_user_profile()
            assert (client.access_token, client.inn) == ("first", "original")

    @pytest.mark.parametrize("sms", [False, True])
    def test_sync_login_reuse_and_restore(self, tmp_path, caplog, sms):
        path = tmp_path / "session.json"
        caplog.set_level(logging.INFO, logger="moy_nalog.client")
        profile = {"inn": "private-account"}
        login = FakeResponse(200, {"token": "first", "refreshToken": "initial", "profile": profile})
        responses = [login, FakeResponse(200, {"approvedReceiptUuid": VALID_RECEIPT_UUID})]
        if sms:
            responses.insert(0, FakeResponse(200, {"challengeToken": "challenge"}))
        with MoyNalogClientSync(session_file=path) as client:
            http = _attach_http(client._client, post=AsyncMock(side_effect=responses))
            if sms:
                phone = "7" + "0" * 10
                challenge = client.request_sms_code(phone)
                client.auth_by_sms(phone, challenge.challenge_token, "0" * 6)
                assert http.post.call_args_list[0].args[0].endswith("/v2/auth/challenge/sms/start")
                assert http.post.call_args_list[1].args[0].endswith("/v1/auth/challenge/sms/verify")
            else:
                client.auth_by_password(profile["inn"], "unused")
            receipt = client.create_receipt_multi([ServiceItem(name="Test", amount=1)])
            assert receipt.print_url == client.get_receipt_print_url(receipt.uuid)
            assert http.post.await_count == 2 + int(sms)
            device = client.device_id
        assert profile["inn"] not in caplog.text and receipt.uuid not in caplog.text
        with MoyNalogClientSync(session_file=path) as restored:
            assert restored.inn == profile["inn"] and restored.device_id == device
            assert restored.refresh_token == "initial"
            assert restored.token_expires_at is None and restored.is_token_expired
            http = _attach_http(
                restored._client, get=AsyncMock(return_value=FakeResponse(200, profile)),
                post=AsyncMock(return_value=FakeResponse(200, {"token": "second"})),
            )
            assert restored.refresh_access_token() and restored.access_token == "second"
            assert restored.get_user_profile().inn == restored.inn
            http.post.assert_awaited_once()
            restored.clear_session()
        assert not path.exists()

    async def test_password_error_becomes_invalid_credentials(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(side_effect=MoyNalogError("Wrong password", code="E1"))
            with pytest.raises(InvalidCredentialsError):
                await client.auth_by_password("123456789012", "bad")

    async def test_generic_error_becomes_authentication_error(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(side_effect=MoyNalogError("Server is down", code="E2"))
            with pytest.raises(AuthenticationError):
                await client.auth_by_password("123456789012", "bad")

    async def test_classification_uses_code_field(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(
                side_effect=MoyNalogError("Auth failed", code="invalid.credentials")
            )
            with pytest.raises(InvalidCredentialsError):
                await client.auth_by_password("123456789012", "bad")

    async def test_sms_limit_classified_as_rate_limit(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(side_effect=MoyNalogError("SMS limit exceeded", code="E3"))
            with pytest.raises(SMSRateLimitError):
                await client.request_sms_code("79001234567")

    async def test_sms_generic_error_classified_as_sms_error(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(side_effect=MoyNalogError("Service unavailable", code="E4"))
            with pytest.raises(SMSError):
                await client.request_sms_code("79001234567")

    async def test_error_message_code_prefix_not_duplicated(self):
        async with MoyNalogClient() as client:
            client._request = AsyncMock(
                side_effect=MoyNalogError("INN is invalid", code="authentication.failed")
            )
            with pytest.raises(AuthenticationError) as exc_info:
                await client.auth_by_password("123456789012", "bad")

            assert str(exc_info.value) == "[authentication.failed] INN is invalid"
            assert str(exc_info.value).count("[authentication.failed]") == 1
            assert exc_info.value.code == "authentication.failed"


class TestRefreshTokenErrorHandling:
    @pytest.mark.parametrize("invalid", [{"token": "bad\nvalue"}, {"token": "new", "refreshToken": 1},
                                         {"token": "new", "profile": {"inn": "other"}}])
    async def test_bad_refresh_leaves_session_intact(self, invalid):
        async with MoyNalogClient() as client:
            client.set_tokens("first", "initial", "account")
            client._request = AsyncMock(return_value=invalid)
            assert not await client.refresh_access_token()
            assert (client.access_token, client.refresh_token, client.inn) == ("first", "initial", "account")

    async def test_missing_expiry_reuses_new_token_until_401(self):
        async with MoyNalogClient() as client:
            client.set_tokens("first", "initial", "account")
            ok = FakeResponse(200, {"content": []}, b"print")
            http = _attach_http(
                client,
                get=AsyncMock(side_effect=[ok, ok, FakeResponse(401), ok]),
                post=AsyncMock(return_value=FakeResponse(200, {"token": "next"})),
            )
            await client.get_incomes()
            assert await client.download_receipt_raw(VALID_RECEIPT_UUID) == b"print"
            assert http.post.await_count == 1
            await client.get_incomes()
            assert http.post.await_count == 2
            assert http.get.await_count == 4

    async def test_failed_proactive_refresh_does_not_repeat_on_401(self):
        async with MoyNalogClient() as client:
            client.set_tokens("first", "initial", "account")
            http = _attach_http(
                client, get=AsyncMock(return_value=FakeResponse(401)),
                post=AsyncMock(return_value=FakeResponse(503)),
            )
            with pytest.raises(TokenExpiredError):
                await client.get_incomes()
            http.post.assert_awaited_once()
            http.get.assert_awaited_once()

    async def test_programming_error_propagates(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012")
            client._request = AsyncMock(side_effect=AttributeError("bug"))
            with pytest.raises(AttributeError):
                await client._do_refresh_token()

    async def test_api_error_returns_false(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012")
            client._request = AsyncMock(side_effect=MoyNalogError("server error"))
            assert await client._do_refresh_token() is False

    async def test_service_unavailable_preserves_tokens_and_returns_false(self, caplog):
        expire_at = _future()
        async with MoyNalogClient() as client:
            client.set_tokens("access", "refresh", "123456789012", expire_at=expire_at)
            client._request = AsyncMock(
                side_effect=ServiceUnavailableError(
                    "Выполняются технические работы с 23:00 МСК до 02:00 МСК"
                )
            )

            with caplog.at_level(logging.WARNING, logger="moy_nalog.client"):
                assert await client.refresh_access_token() is False

            assert client.access_token == "access"
            assert client.refresh_token == "refresh"
            assert client.token_expires_at == expire_at
            assert "FNS is temporarily unavailable" in caplog.text
            assert "Failed to refresh token" not in caplog.text


class TestServiceUnavailableHandling:
    async def test_503_is_typed_and_not_retried(self):
        async with MoyNalogClient(max_retries=3) as client:
            http = _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(503, {"message": "Try later"})),
            )

            with pytest.raises(ServiceUnavailableError) as exc_info:
                await client._request("GET", "/x")

            assert exc_info.value.message == "Try later"
            assert http.get.await_count == 1

    async def test_maintenance_message_is_typed_when_status_is_not_503(self):
        message = "Выполняются технические работы с 23:00 МСК до 02:00 МСК"
        async with MoyNalogClient() as client:
            _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(500, {"message": message})),
            )

            with pytest.raises(ServiceUnavailableError) as exc_info:
                await client._request("GET", "/x")

            assert exc_info.value.message == message

    async def test_service_unavailable_code_is_typed(self):
        async with MoyNalogClient() as client:
            _attach_http(
                client,
                get=AsyncMock(
                    return_value=FakeResponse(
                        500,
                        {"message": "Try later", "code": "service_unavailable"},
                    )
                ),
            )

            with pytest.raises(ServiceUnavailableError) as exc_info:
                await client._request("GET", "/x")

            assert exc_info.value.code == "service_unavailable"

    async def test_unrelated_server_error_remains_generic(self):
        async with MoyNalogClient() as client:
            _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(500, {"message": "Internal error"})),
            )

            with pytest.raises(MoyNalogError) as exc_info:
                await client._request("GET", "/x")

            assert type(exc_info.value) is MoyNalogError

    @pytest.mark.parametrize(
        ("method_name", "args"),
        [
            ("auth_by_password", ("123456789012", "password")),
            ("request_sms_code", ("79001234567",)),
            ("auth_by_sms", ("79001234567", "challenge", "123456")),
            ("create_receipt", ("Service", Decimal("100"))),
            ("cancel_receipt", (VALID_RECEIPT_UUID,)),
            ("get_receipt", (VALID_RECEIPT_UUID,)),
        ],
    )
    async def test_public_operations_preserve_typed_error(self, method_name, args):
        async with MoyNalogClient() as client:
            client.set_tokens("access", "refresh", "123456789012", expire_at=_future())
            client._request = AsyncMock(
                side_effect=ServiceUnavailableError("FNS is temporarily unavailable")
            )

            with pytest.raises(ServiceUnavailableError):
                await getattr(client, method_name)(*args)

    async def test_raw_receipt_download_raises_without_retry(self):
        async with MoyNalogClient(max_retries=3) as client:
            client.set_tokens("access", "refresh", "123456789012", expire_at=_future())
            http = _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(503, {"message": "Try later"})),
            )

            with pytest.raises(ServiceUnavailableError):
                await client.download_receipt_raw(VALID_RECEIPT_UUID)

            assert http.get.await_count == 1


class TestRequestRetry:
    async def test_concurrent_first_use_builds_one_http_client_off_loop(self, monkeypatch):
        async with MoyNalogClient() as client:
            create = client._create_client
            threads = []

            def build():
                threads.append(get_ident())
                return create()

            monkeypatch.setattr(client, "_create_client", build)
            first, second = await asyncio.gather(client._get_client(), client._get_client())
            assert first is second
            assert len(threads) == 1 and threads[0] != get_ident()
        assert first.is_closed

    @pytest.mark.parametrize("operation", ["profile", "create", "download", "refresh"])
    async def test_session_change_blocks_stale_responses_and_replays(self, operation):
        async with MoyNalogClient() as client:
            def switch(*args, **kwargs):
                client.set_tokens("second", "rotated", "other", expire_at=_future())
                if operation == "profile":
                    return FakeResponse(200, {"inn": "original"})
                if operation == "refresh":
                    return FakeResponse(200, {"token": "stale"})
                return FakeResponse(401)

            client.set_tokens("first", "initial", "original", None if operation == "refresh" else _future())
            http = _attach_http(client, get=AsyncMock(side_effect=switch), post=AsyncMock(side_effect=switch))
            with pytest.raises(ReceiptCreationUnknownError if operation == "create" else AuthenticationError):
                if operation == "create":
                    await client.create_receipt("Service", 1)
                elif operation == "download":
                    await client.download_receipt_raw(VALID_RECEIPT_UUID)
                else:
                    await client.get_user_profile()
            assert client.inn == "other"
            assert client.access_token == "second"
            assert http.get.await_count + http.post.await_count == 1

    @pytest.mark.parametrize("method,location,allowed", [
        ("POST", "/other", False),
        ("POST", "https://other.invalid/path", False),
        ("GET", "http://lknpd.nalog.ru/path", False),
        ("GET", "https://other.invalid/path", False),
        ("GET", "/other", True),
    ])
    async def test_redirect_policy(self, method, location, allowed):
        requests = []

        def handle(request):
            requests.append(request.method)
            if len(requests) == 1:
                return httpx.Response(307, headers={"location": location})
            return httpx.Response(200, json={"ok": True})

        async with MoyNalogClient() as client:
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            if allowed:
                assert await client._request(method, "/x") == {"ok": True}
            else:
                with pytest.raises(MoyNalogError):
                    await client._request(method, "/x")
            assert len(requests) == 1 + int(allowed)

    async def test_404_remains_generic_without_not_found_opt_in(self):
        async with MoyNalogClient() as client:
            _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(404, {"message": "Not found"})),
            )

            with pytest.raises(MoyNalogError) as exc_info:
                await client._request("GET", "/x")

            assert type(exc_info.value) is MoyNalogError

    async def test_401_refreshes_and_retries_in_loop(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012", expire_at=_future())
            client._do_refresh_token = AsyncMock(return_value=True)
            _attach_http(
                client,
                get=AsyncMock(side_effect=[FakeResponse(401), FakeResponse(200, {"ok": True})]),
            )

            result = await client._request("GET", "/x", with_auth=True)

            assert result == {"ok": True}
            client._do_refresh_token.assert_awaited_once()
            assert client._client.get.await_count == 2

    async def test_401_refresh_attempted_only_once(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012", expire_at=_future())
            client._do_refresh_token = AsyncMock(return_value=True)
            _attach_http(client, get=AsyncMock(return_value=FakeResponse(401)))

            with pytest.raises(TokenExpiredError):
                await client._request("GET", "/x", with_auth=True)

            client._do_refresh_token.assert_awaited_once()

    async def test_unexpected_error_raises_without_retry(self):
        async with MoyNalogClient() as client:
            _attach_http(client, get=AsyncMock(side_effect=ValueError("boom")))
            with pytest.raises(MoyNalogError):
                await client._request("GET", "/x")
            assert client._client.get.await_count == 1


class TestDownloadReceiptRaw:
    async def test_raises_rate_limit_on_429(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012", expire_at=_future())
            _attach_http(client, get=AsyncMock(return_value=FakeResponse(429)))
            with pytest.raises(RateLimitError):
                await client.download_receipt_raw(VALID_RECEIPT_UUID)

    async def test_raises_token_expired_when_refresh_unavailable(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", inn="123456789012", expire_at=_future())
            _attach_http(client, get=AsyncMock(return_value=FakeResponse(401)))
            with pytest.raises(TokenExpiredError):
                await client.download_receipt_raw(VALID_RECEIPT_UUID)

    async def test_refreshes_and_returns_content_on_retry(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012", expire_at=_future())
            client._do_refresh_token = AsyncMock(return_value=True)
            _attach_http(
                client,
                get=AsyncMock(side_effect=[FakeResponse(401), FakeResponse(200, content=b"PDF")]),
            )
            result = await client.download_receipt_raw(VALID_RECEIPT_UUID)
            assert result == b"PDF"
            client._do_refresh_token.assert_awaited_once()

    async def test_returns_none_on_404(self):
        async with MoyNalogClient() as client:
            client.set_tokens("t", "refresh", "123456789012", expire_at=_future())
            _attach_http(client, get=AsyncMock(return_value=FakeResponse(404)))
            assert await client.download_receipt_raw(VALID_RECEIPT_UUID) is None


class TestSyncLoopGuard:
    async def test_rejects_use_from_async_context(self):
        sync = MoyNalogClientSync()
        with pytest.raises(RuntimeError, match="async"):
            sync._get_loop()


class TestReceiptCreationOutcome:
    async def test_invalid_server_id_keeps_payload(self):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="account")
            http = _attach_http(client, post=AsyncMock(return_value=FakeResponse(
                200, {"approvedReceiptUuid": "invalid/path"},
            )))
            with pytest.raises(ReceiptCreationUnknownError) as exc:
                await client.create_receipt("Service", 1)
            assert exc.value.payload == http.post.call_args.kwargs["json"]
            http.post.assert_awaited_once()

    @pytest.mark.parametrize("body", [
        "<html>", "[]", '{"success": false}', '{"code":"receipt.invalid"}',
        '{"approvedReceiptUuid":"other12345"}',
    ])
    async def test_invalid_cancellation_is_not_success(self, body):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="account")
            http = _attach_http(client, post=AsyncMock(return_value=httpx.Response(200, text=body)))
            with pytest.raises(ReceiptError):
                await client.cancel_receipt(VALID_RECEIPT_UUID)
            http.post.assert_awaited_once()

    @pytest.mark.parametrize("status,error", [(401, TokenExpiredError), (429, RateLimitError)])
    async def test_strict_cancellation_preserves_error(self, status, error):
        async with MoyNalogClient(strict_api_errors=True) as client:
            client.set_tokens("test", inn="account")
            http = _attach_http(client, post=AsyncMock(return_value=FakeResponse(status)))
            with pytest.raises(error):
                await client.cancel_receipt(VALID_RECEIPT_UUID)
            http.post.assert_awaited_once()

    @pytest.mark.parametrize("multi", [False, True])
    async def test_accepted_receipt_lost_response_then_duplicate(self, multi):
        submissions = []
        registered = []
        item = ServiceItem(name="Service", amount=Decimal("100.00"))
        duplicate = {"code": "receipt.duplication", "message": "Receipt already exists"}

        def handle(request):
            if request.method == "POST":
                assert request.url.path == "/api/v1/income"
                submissions.append(request.content)
                if len(submissions) == 1:
                    registered.append({
                        **json.loads(request.content),
                        "approvedReceiptUuid": "abcd123456",
                    })
                    raise httpx.ReadTimeout("Response lost after registration", request=request)
                return httpx.Response(400, json=duplicate)
            assert request.url.path == "/api/v1/incomes"
            return httpx.Response(200, json={"content": registered})

        async with MoyNalogClient(max_retries=3) as client:
            client.set_tokens("test", inn="test-account")
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))

            async def retry_delay(*args):
                item.name = "Changed while waiting"

            client._retry_delay = AsyncMock(side_effect=retry_delay)
            with pytest.raises(DuplicateReceiptError) as exc_info:
                if multi:
                    await client.create_receipt_multi([item])
                else:
                    await client.create_receipt(item.name, item.amount)

            error = exc_info.value
            assert isinstance(error, ReceiptError)
            assert error.code == "receipt.duplication"
            assert error.response == duplicate
            assert len(submissions) == 2
            assert submissions[0] == submissions[1]
            assert error.payload == json.loads(submissions[0])
            changed_copy = error.payload
            changed_copy["services"][0]["name"] = "Changed by caller"
            assert error.payload["services"][0]["name"] == "Service"
            assert "operationTime" not in str(error)
            client._retry_delay.assert_awaited_once()

            candidates = await client.find_receipt_candidates(error.payload)
            assert [r.uuid for r in candidates] == ["abcd123456"]
            assert len(registered) == 1
            assert len(submissions) == 2

    @pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ReadError])
    async def test_exhausted_network_attempts_have_unknown_outcome(self, failure):
        async with MoyNalogClient(max_retries=2) as client:
            client.set_tokens("test", inn="test-account")
            client._retry_delay = AsyncMock()
            http = _attach_http(client, post=AsyncMock(side_effect=failure("Response lost")))
            with pytest.raises(ReceiptCreationUnknownError) as exc_info:
                await client.create_receipt("Service", 100)
            assert type(exc_info.value) is ReceiptCreationUnknownError
            assert isinstance(exc_info.value.__cause__, NetworkError)
            assert http.post.await_count == 2
            assert exc_info.value.payload == http.post.call_args.kwargs["json"]

    @pytest.mark.parametrize("body", ["", "not-json", "[]", "{}", '{"approvedReceiptUuid": 123}'])
    @pytest.mark.parametrize("status", [200, 500])
    async def test_unusable_response_is_unknown_and_not_retried(self, body, status):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(client, post=AsyncMock(return_value=httpx.Response(status, text=body)))
            with pytest.raises(ReceiptCreationUnknownError):
                await client.create_receipt("Service", 100)
            assert http.post.await_count == 1

    @pytest.mark.parametrize("lost_response", [False, True])
    @pytest.mark.parametrize(
        ("status", "code", "error_type"),
        [
            (400, "receipt.invalid", ReceiptError),
            (401, "unauthorized", TokenExpiredError),
            (429, "rate.limit", RateLimitError),
            (503, "service_unavailable", ServiceUnavailableError),
            (500, "internal.error", ReceiptCreationUnknownError),
            (400, "receipt.duplication", DuplicateReceiptError),
            (503, "receipt.duplication", DuplicateReceiptError),
        ],
    )
    async def test_api_failure_does_not_erase_a_lost_response(
        self, lost_response, status, code, error_type,
    ):
        responses = [FakeResponse(status, {"code": code, "message": "Rejected"})]
        if lost_response:
            responses.insert(0, httpx.ReadTimeout("Response lost"))
        expected = (
            ReceiptCreationUnknownError
            if lost_response and error_type is not DuplicateReceiptError
            else error_type
        )
        async with MoyNalogClient(strict_api_errors=True) as client:
            client.set_tokens("test", inn="test-account")
            client._retry_delay = AsyncMock()
            http = _attach_http(client, post=AsyncMock(side_effect=responses))
            with pytest.raises(expected) as exc_info:
                await client.create_receipt("Service", 100)
            assert type(exc_info.value) is expected
            assert http.post.await_count == 1 + int(lost_response)

    async def test_token_refresh_reuses_the_creation_payload(self):
        item = ServiceItem(name="Service", amount=Decimal("100"))

        async def refresh():
            item.name = "Changed while refreshing"
            return True

        async with MoyNalogClient() as client:
            client.set_tokens("test", "refresh", "test-account", expire_at=_future())
            client._do_refresh_token = AsyncMock(side_effect=refresh)
            http = _attach_http(client, post=AsyncMock(side_effect=[
                FakeResponse(401), FakeResponse(200, {"approvedReceiptUuid": "abcd123456"}),
            ]))
            receipt = await client.create_receipt_multi([item])
            assert receipt.uuid == "abcd123456"
            assert receipt.services[0]["name"] == "Service"
            assert http.post.call_args_list[0].kwargs["json"] == http.post.call_args_list[1].kwargs["json"]
            client._do_refresh_token.assert_awaited_once()

    def test_sync_preserves_duplicate_and_exposes_read_only_lookup(self):
        with MoyNalogClientSync() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(
                client._client,
                post=AsyncMock(return_value=FakeResponse(400, {"code": "receipt.duplication"})),
                get=AsyncMock(return_value=FakeResponse(200, {"content": []})),
            )
            with pytest.raises(DuplicateReceiptError) as exc_info:
                client.create_receipt("Service", 100)
            assert client.find_receipt_candidates(exc_info.value.payload) == []
            assert http.post.await_count == 1
            assert http.get.await_count == 1


class TestReceiptCandidateLookup:
    @pytest.mark.parametrize("page", [
        {"content": [], "currentOffset": 2}, {"content": [], "totalCount": 1},
    ])
    async def test_inconsistent_page_never_confirms_absence(self, page):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="account")
            http = _attach_http(client, post=AsyncMock(return_value=FakeResponse(200)),
                                get=AsyncMock(return_value=FakeResponse(200, page)))
            with pytest.raises(ReceiptCreationUnknownError) as exc:
                await client.create_receipt("Service", 1)
            with pytest.raises(ReceiptCreationUnknownError, match="pagination"):
                await client.find_receipt_candidates(exc.value.payload)
            http.get.assert_awaited_once()

    async def test_invalid_pages_and_dates_do_not_reach_http(self):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="account")
            client._request = AsyncMock()
            for params in ({"limit": 0}, {"offset": -1},
                           {"from_date": datetime(2026, 2, 1), "to_date": datetime(2026, 1, 1)}):
                with pytest.raises(ValidationError):
                    await client.get_incomes(**params)
            client._request.assert_not_awaited()

    async def test_pagination_matching_and_utc_date(self):
        payload = {
            "operationTime": "2026-09-28T01:00:00+03:00",
            "requestTime": "2026-09-28T01:00:00+03:00",
            "services": [{"name": "Service", "amount": "100.00", "quantity": 1}],
            "totalAmount": "100.00",
            "paymentType": "CASH",
            "client": {"incomeType": "FROM_INDIVIDUAL"},
        }
        match = {**payload, "approvedReceiptUuid": "abcd123456"}
        others = [
            {**match, "totalAmount": "200"},
            {**match, "services": [{"name": "Other", "amount": "100", "quantity": 1}]},
            {**match, "services": []},
            {**match, "services": [{"name": "Service", "amount": "invalid"}]},
            {**match, "paymentType": "WIRE"},
            {**match, "incomeType": "FROM_LEGAL_ENTITY"},
            {**match, "operationTime": "2026-09-28T01:00:01+03:00"},
            {**match, "cancellationInfo": {"comment": "Mistake"}},
        ]
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(client, get=AsyncMock(side_effect=[
                FakeResponse(200, {"content": others, "hasMore": True, "currentOffset": 0}),
                FakeResponse(200, {"content": [
                    {**match, "totalAmount": "100", "operationTime": "2026-09-27T22:00:00Z"},
                    {**match, "approvedReceiptUuid": "efgh123456"},
                ], "currentOffset": len(others)}),
            ]))
            candidates = await client.find_receipt_candidates(payload)
            assert [r.uuid for r in candidates] == ["abcd123456", "efgh123456"]
            params = [call.kwargs["params"] for call in http.get.call_args_list]
            assert [p["offset"] for p in params] == [0, len(others)]
            assert params[0]["from"] == "2026-09-27T00:00:00.000Z"
            assert params[0]["to"] == "2026-09-27T23:59:59.999Z"
            http.post.assert_not_called()

    @pytest.mark.parametrize("payload", [{}, {"operationTime": None}, {"operationTime": "2026-09-28"}])
    async def test_invalid_payload_rejected_without_request(self, payload):
        async with MoyNalogClient() as client:
            client.get_incomes = AsyncMock()
            with pytest.raises(ValidationError):
                await client.find_receipt_candidates(payload)
            client.get_incomes.assert_not_awaited()

    async def test_incomplete_lookup_does_not_report_no_match(self):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(client, post=AsyncMock(return_value=FakeResponse(400, {
                "code": "receipt.duplication",
            })), get=AsyncMock(return_value=FakeResponse(200, {"content": [], "hasMore": True})))
            with pytest.raises(DuplicateReceiptError) as exc_info:
                await client.create_receipt("Service", 100)
            with pytest.raises(ReceiptCreationUnknownError, match="pagination"):
                await client.find_receipt_candidates(exc_info.value.payload)
            assert http.get.await_count == 1


class TestFNSReceiptIdentifiers:
    @pytest.mark.parametrize("identifier", ["abcd123456", "ABCD123456", VALID_RECEIPT_UUID])
    async def test_identifier_works_for_all_receipt_operations(self, identifier):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(200, {"ok": True}, content=b"receipt")),
                post=AsyncMock(return_value=FakeResponse(200, {})),
            )
            value = f"  {identifier}  "
            assert await client.get_receipt(value) == {"ok": True}
            assert http.get.call_args.args[0].endswith(f"/test-account/{identifier}/json")
            assert await client.download_receipt_raw(value) == b"receipt"
            assert http.get.call_args.args[0].endswith(f"/test-account/{identifier}/json")
            assert client.get_receipt_print_url(value).endswith(f"/test-account/{identifier}/print")
            assert (await client.cancel_receipt(value)).uuid == identifier
            assert http.post.call_args.kwargs["json"]["receiptUuid"] == identifier

    @pytest.mark.parametrize("value", [None, 123, "abc123", "abcdefghijk", "../abcdefg", "abcd?12345", "абвг123456"])
    async def test_invalid_identifier_never_reaches_http(self, value):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            client._request = AsyncMock()
            client._get_client = AsyncMock()
            for method in (client.get_receipt, client.download_receipt_raw, client.cancel_receipt):
                with pytest.raises(ValidationError):
                    await method(value)
            with pytest.raises(ValidationError):
                client.get_receipt_print_url(value)
            client._request.assert_not_awaited()
            client._get_client.assert_not_awaited()


class TestAuditRegressions:
    @pytest.mark.parametrize("download", [False, True])
    async def test_401_replay_still_stops_after_one_refresh(self, download):
        async with MoyNalogClient(max_retries=1, strict_api_errors=True) as client:
            client.set_tokens("old-access", "refresh", "test-account", expire_at=_future())
            http = _attach_http(
                client,
                get=AsyncMock(return_value=FakeResponse(401)),
                post=AsyncMock(return_value=FakeResponse(200, {"token": "new-access"})),
            )
            with pytest.raises(TokenExpiredError):
                if download:
                    await client.download_receipt_raw("abcd123456")
                else:
                    await client.get_receipt("abcd123456")
            assert http.get.await_count == 2
            assert http.post.await_count == 1

    @pytest.mark.parametrize("operation", ["get", "download", "create"])
    @pytest.mark.parametrize("prior_timeout", [False, True])
    async def test_401_replay_has_its_own_budget(self, operation, prior_timeout):
        requests = []
        refreshes = []

        def handle(request):
            if request.url.path.endswith("/auth/token"):
                refreshes.append(request)
                return httpx.Response(200, json={"token": "new-access"})
            requests.append(request)
            if prior_timeout and len(requests) == 1:
                raise httpx.ReadTimeout("Response lost", request=request)
            if request.headers["Authorization"] == "Bearer old-access":
                return httpx.Response(401)
            return httpx.Response(200, json={"approvedReceiptUuid": "abcd123456"})

        async with MoyNalogClient(max_retries=1 + int(prior_timeout)) as client:
            client.set_tokens("old-access", "refresh", "test-account", expire_at=_future())
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            client._retry_delay = AsyncMock()
            if operation == "download":
                assert await client.download_receipt_raw("abcd123456")
            elif operation == "create":
                assert (await client.create_receipt("Service", 100)).uuid == "abcd123456"
                assert len({request.content for request in requests}) == 1
            else:
                assert await client.get_receipt("abcd123456")
            assert len(requests) == 2 + int(prior_timeout)
            assert len(refreshes) == 1
            assert client._retry_delay.await_count == int(prior_timeout)

    @pytest.mark.parametrize("download", [False, True])
    @pytest.mark.parametrize("status", [400, 401, 403, 405, 422, 429, 503])
    @pytest.mark.parametrize("body", ["not JSON", "[]", "null", '{"message": [], "code": {}}'])
    async def test_http_errors_keep_their_type_with_malformed_bodies(self, download, status, body):
        expected = {
            401: TokenExpiredError, 429: RateLimitError, 503: ServiceUnavailableError,
        }.get(status, MoyNalogError)
        async with MoyNalogClient(strict_api_errors=True) as client:
            client.set_tokens("test", inn="test-account")
            client._retry_delay = AsyncMock()
            http = _attach_http(client, get=AsyncMock(return_value=httpx.Response(status, text=body)))
            with pytest.raises(expected) as exc_info:
                if download:
                    await client.download_receipt_raw("abcd123456")
                else:
                    await client.get_receipt("abcd123456")
            assert type(exc_info.value) is expected
            assert http.get.await_count == 1
            client._retry_delay.assert_not_awaited()

    async def test_download_keeps_bounded_server_retries_and_api_details(self):
        async with MoyNalogClient(max_retries=2, strict_api_errors=True) as client:
            client.set_tokens("test", inn="test-account")
            client._retry_delay = AsyncMock()
            http = _attach_http(client, get=AsyncMock(return_value=FakeResponse(502)))
            assert await client.download_receipt_raw("abcd123456") is None
            assert http.get.await_count == 2
            client._retry_delay.assert_awaited_once()
            data = {"exceptionMessage": "Forbidden", "code": "receipt.forbidden"}
            http.get = AsyncMock(return_value=FakeResponse(403, data))
            with pytest.raises(MoyNalogError) as exc_info:
                await client.download_receipt_raw("abcd123456")
            assert exc_info.value.message == "Forbidden"
            assert exc_info.value.code == "receipt.forbidden"
            assert exc_info.value.response == data

    @pytest.mark.parametrize(("proxy", "expected"), [
        ("http://user:p@ss@proxy.test:8080", "http://user:p%40ss@proxy.test:8080"),
        ("http://u%40:p%25%2F@proxy.test", "http://u%40:p%25%2F@proxy.test"),
        ("socks5://user:p%40ss@[::1]:1080", "socks5://user:p%40ss@[::1]:1080"),
        ("http://user:@[::1]:8080", "http://user:@[::1]:8080"),
        ("http://:pass@[::1]", "http://:pass@[::1]"),
        ("http://user@[::1]", "http://user@[::1]"),
        ("http://[::1]:8080", "http://[::1]:8080"),
        ("http://user:p%zz@proxy.test", "http://user:p%25zz@proxy.test"),
    ])
    def test_proxy_credentials_are_encoded_once(self, proxy, expected):
        encoded = MoyNalogClient._encode_proxy_url(proxy)
        assert encoded == expected
        assert MoyNalogClient._encode_proxy_url(encoded) == expected

    @pytest.mark.parametrize("body", [
        "", "not JSON", "[]", "null", "{}", '{"content": null}', '{"content": {}}',
        '{"content": [{"approvedReceiptUuid": "abcd123456"}]}',
    ])
    @pytest.mark.parametrize("lookup", [False, True])
    async def test_malformed_incomes_cannot_become_no_matches(self, body, lookup):
        payload = {
            "operationTime": "2026-09-28T12:00:00Z", "totalAmount": "100",
            "services": [{"name": "Service", "amount": "100", "quantity": 1}],
            "paymentType": "CASH", "client": {"incomeType": "FROM_INDIVIDUAL"},
        }
        async with MoyNalogClient(strict_api_errors=not lookup) as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(client, get=AsyncMock(return_value=httpx.Response(200, text=body)))
            with pytest.raises(MoyNalogError, match="Invalid income list response"):
                if lookup:
                    await client.find_receipt_candidates(payload)
                else:
                    await client.get_incomes()
            assert http.get.await_count == 1

    @pytest.mark.parametrize("key", ["content", "items"])
    async def test_explicit_empty_income_list_is_valid(self, key):
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            _attach_http(client, get=AsyncMock(return_value=FakeResponse(200, {key: []})))
            incomes = await client.get_incomes()
            assert incomes.items == []
            assert not incomes.has_more

    @pytest.mark.parametrize("with_metadata", [False, True])
    async def test_cancelled_receipt_retains_status_and_server_fields(self, with_metadata):
        operation_time = datetime(2026, 9, 28, 12, tzinfo=timezone.utc)
        metadata = {"registerTime": "2026-09-28T12:01:00Z", "comment": "Server reason"}
        data = {"approvedReceiptUuid": "abcd123456", "totalAmount": "125.50", "name": "Service"}
        if with_metadata:
            data["cancellationInfo"] = metadata
        async with MoyNalogClient() as client:
            client.set_tokens("test", inn="test-account")
            client._request = AsyncMock(return_value=data)
            receipt = await client.cancel_receipt("abcd123456", CancelReason.MISTAKE, operation_time)
            assert receipt.is_cancelled
            assert receipt.total_amount == Decimal("125.50")
            assert receipt.name == "Service"
            if with_metadata:
                assert receipt.cancellation_info.comment == "Server reason"
                assert receipt.cancellation_info.register_time.minute == 1
                assert receipt.cancellation_info.operation_time is None
            else:
                assert receipt.cancellation_info.comment == CancelReason.MISTAKE.value
                assert receipt.cancellation_info.operation_time == operation_time
                assert receipt.cancellation_info.register_time is None

    @pytest.mark.parametrize("profile", [{}, {"profile": None}, {"profile": {}}])
    @pytest.mark.parametrize("existing_session", [False, True])
    @pytest.mark.parametrize("sms", [False, True])
    async def test_invalid_auth_response_keeps_session_unchanged(self, tmp_path, profile, existing_session, sms):
        client = MoyNalogClient(session_file=tmp_path / "session.json")
        if existing_session:
            client.set_tokens("old-access", "old-refresh", "test-account", expire_at=_future())
        before = (client.access_token, client.refresh_token, client.inn, client.token_expires_at)
        client._request = AsyncMock(return_value={
            "token": "new-access", "refreshToken": "new-refresh", **profile,
        })
        client._save_session_async = AsyncMock()
        with pytest.raises(ModelValidationError):
            if sms:
                await client.auth_by_sms("70000000000", "challenge", "000000")
            else:
                await client.auth_by_password("test-account", "test-password")
        assert (client.access_token, client.refresh_token, client.inn, client.token_expires_at) == before
        client._save_session_async.assert_not_awaited()

    @pytest.mark.parametrize("mode", ["proactive", "401", "late-401", "explicit", "failed"])
    async def test_parallel_operations_share_one_refresh(self, tmp_path, mode):
        refresh_started = asyncio.Event()
        allow_refresh = asyncio.Event()
        both_requests_started = asyncio.Event()
        refresh_finished = asyncio.Event()
        refresh_payloads = []
        old_requests = []

        async def handle(request):
            if request.url.path.endswith("/auth/token"):
                refresh_payloads.append(json.loads(request.content))
                refresh_started.set()
                await allow_refresh.wait()
                if mode == "failed":
                    return httpx.Response(503)
                return httpx.Response(200, json={"token": "new-access", "refreshToken": "rotated"})
            if mode in ("401", "late-401") and request.headers["Authorization"] == "Bearer old-access":
                old_requests.append(request)
                if len(old_requests) == 2:
                    both_requests_started.set()
                    if mode == "late-401":
                        await refresh_finished.wait()
                else:
                    await both_requests_started.wait()
                return httpx.Response(401)
            if mode != "failed":
                assert request.headers["Authorization"] == "Bearer new-access"
            return httpx.Response(200, json={"ok": True})

        async with MoyNalogClient(session_file=tmp_path / "session.json") as client:
            client.set_tokens(
                "old-access", "refresh", "test-account",
                expire_at=None if mode in ("proactive", "failed") else _future(),
            )
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            client._save_session_async = AsyncMock(side_effect=refresh_finished.set)
            if mode == "explicit":
                operations = [client.refresh_access_token(), client.refresh_access_token()]
            else:
                operations = [client.get_receipt("abcd123456"), client.download_receipt_raw("abcd123456")]
            pending = asyncio.gather(*operations)
            await asyncio.wait_for(refresh_started.wait(), timeout=2)
            allow_refresh.set()
            results = await asyncio.wait_for(pending, timeout=2)
            assert all(results)
            assert len(refresh_payloads) == 1
            assert refresh_payloads[0]["refreshToken"] == "refresh"
            assert client._save_session_async.await_count == (0 if mode == "failed" else 1)

    async def test_cancelled_waiter_does_not_cancel_shared_refresh(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def refresh(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"token": "new-access"}

        async with MoyNalogClient() as client:
            client.set_tokens("old-access", "refresh", "test-account")
            client._request = AsyncMock(side_effect=refresh)
            cancelled = asyncio.create_task(client.refresh_access_token())
            await asyncio.wait_for(started.wait(), timeout=2)
            other = asyncio.create_task(client.refresh_access_token())
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            finish.set()
            assert await asyncio.wait_for(other, timeout=2)
            assert client.access_token == "new-access"
            client._request.assert_awaited_once()

    def test_sync_adapter_preserves_corrected_results_and_errors(self):
        with MoyNalogClientSync(max_retries=1, strict_api_errors=True) as client:
            client.set_tokens("old-access", "refresh", "test-account", expire_at=_future())
            http = _attach_http(
                client._client,
                get=AsyncMock(side_effect=[FakeResponse(401), FakeResponse(200, {"ok": True})]),
                post=AsyncMock(return_value=FakeResponse(200, {"token": "new-access"})),
            )
            assert client.get_receipt("abcd123456") == {"ok": True}
            assert client.access_token == "new-access"
            http.post = AsyncMock(return_value=FakeResponse(200, {}))
            assert client.cancel_receipt("abcd123456").is_cancelled
            http.get = AsyncMock(return_value=FakeResponse(403))
            with pytest.raises(MoyNalogError):
                client.download_receipt_raw("abcd123456")
            http.get = AsyncMock(return_value=FakeResponse(200, {}))
            with pytest.raises(MoyNalogError, match="Invalid income list response"):
                client.get_incomes()


class TestReleaseCompatibility:
    @pytest.mark.parametrize("strict", [False, True])
    @pytest.mark.parametrize(("status", "specific_error"), [(401, TokenExpiredError), (429, RateLimitError)])
    async def test_creation_keeps_legacy_error_handlers_by_default(self, strict, status, specific_error):
        async with MoyNalogClient(strict_api_errors=strict) as client:
            client.set_tokens("test", inn="test-account")
            _attach_http(client, post=AsyncMock(return_value=FakeResponse(status)))
            expected = specific_error if strict else ReceiptError
            with pytest.raises(expected) as exc_info:
                await client.create_receipt("Service", 100)
            assert type(exc_info.value) is expected

    def test_sync_defaults_keep_legacy_download_and_income_results(self):
        with MoyNalogClientSync() as client:
            client.set_tokens("test", inn="test-account")
            http = _attach_http(client._client, get=AsyncMock(return_value=FakeResponse(403)))
            client._client._retry_delay = AsyncMock()
            assert client.download_receipt_raw("abcd123456") is None
            assert http.get.await_count == 1
            client._client._retry_delay.assert_not_awaited()
            http.get = AsyncMock(return_value=FakeResponse(200, {}))
            assert client.get_incomes().items == []
            http.get = AsyncMock(return_value=FakeResponse(200, {"content": None}))
            with pytest.raises(ModelValidationError):
                client.get_incomes()

    @pytest.mark.parametrize("proxy", [None, "http://user:p%40ss@[::1]:8080", "https://proxy.example.test:8080"])
    async def test_transport_construction_on_supported_httpx_versions(self, proxy):
        async with MoyNalogClient(proxy=proxy) as client:
            transport = await client._get_client()
            assert not transport.is_closed
        assert transport.is_closed

    @pytest.mark.parametrize("replace_session", [False, True])
    async def test_in_flight_refresh_cannot_restore_or_replace_a_new_session(self, replace_session):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def refresh(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"token": "stale-access", "refreshToken": "stale-refresh"}

        async with MoyNalogClient() as client:
            client.set_tokens("old-access", "old-refresh", "old-account")
            client._request = AsyncMock(side_effect=refresh)
            pending = asyncio.create_task(client.refresh_access_token())
            await asyncio.wait_for(started.wait(), timeout=2)
            client.clear_session()
            if replace_session:
                client.set_tokens("new-access", "new-refresh", "new-account")
            finish.set()
            assert not await asyncio.wait_for(pending, timeout=2)
            assert client.access_token == ("new-access" if replace_session else None)
            assert client.inn == ("new-account" if replace_session else None)
