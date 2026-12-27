"""
Async client for Moy Nalog API (lknpd.nalog.ru).

The most complete and modern Python client for Russian self-employed tax service.
"""

import asyncio
import inspect
import logging
import os
import secrets
import stat
import string
from collections.abc import Coroutine
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import mkstemp
from threading import Lock
from types import TracebackType
from typing import Any, TypeVar
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError as ModelValidationError

from .enums import CancelReason, PaymentType
from .exceptions import (
    AuthenticationError,
    DuplicateReceiptError,
    InvalidCredentialsError,
    InvalidSMSCodeError,
    MoyNalogError,
    NetworkError,
    RateLimitError,
    ReceiptCreationUnknownError,
    ReceiptError,
    ServiceUnavailableError,
    SMSError,
    SMSRateLimitError,
    TokenExpiredError,
    ValidationError,
)
from .models import (
    AuthResult,
    Client,
    IncomeList,
    Receipt,
    ServiceItem,
    SessionData,
    SMSChallenge,
    UserProfile,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class _ResourceNotFoundError(MoyNalogError):
    """Internal marker for an HTTP 404 response."""


class MoyNalogClient:
    """
    Async client for Moy Nalog API (self-employed tax service).

    Features:
    - Password and SMS authentication
    - Automatic token refresh
    - Session persistence (optional)
    - Retry with exponential backoff
    - Full type hints and Pydantic validation
    - Multiple receipt items support
    - Income list with pagination

    Example:
        async with MoyNalogClient() as client:
            await client.auth_by_password("1234567890", "password")
            receipt = await client.create_receipt(
                name="Consulting services",
                amount=Decimal("5000.00")
            )
            print(f"Receipt: {receipt.print_url}")
    """

    API_URL_V1 = "https://lknpd.nalog.ru/api/v1"
    API_URL_V2 = "https://lknpd.nalog.ru/api/v2"

    DEFAULT_TIMEOUT = 30.0
    TOKEN_REFRESH_MARGIN = 60

    RETRY_BASE_DELAY = 1.0
    RETRY_MAX_DELAY = 8.0
    RETRY_JITTER = 1.0

    DEFAULT_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        timezone: str = "Europe/Moscow",
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 3,
        session_file: str | Path | None = None,
        auto_refresh_token: bool = True,
        proxy: str | None = None,
        verify_ssl: bool = True,
        user_agent: str | None = None,
        strict_api_errors: bool = False,
    ) -> None:
        """
        Initialize the API client.

        Args:
            timezone: Timezone for receipts (default: Europe/Moscow)
            timeout: Request timeout in seconds
            max_retries: Maximum retry attempts for failed requests
            session_file: Path to session file for persistence (optional)
            auto_refresh_token: Automatically refresh expired tokens
            proxy: Proxy URL for requests. Supports HTTP/HTTPS and SOCKS5 proxies.
                   Examples:
                   - "http://user:pass@proxy.example.com:8080"
                   - "https://proxy.example.com:8080"
                   - "socks5://user:pass@proxy.example.com:1080"
                   For SOCKS5 support, install with: pip install moy-nalog-api[socks]
            verify_ssl: Verify SSL certificates (default: True).
                   Set to False when using proxy servers that intercept SSL traffic.
            user_agent: Custom User-Agent header (optional).
            strict_api_errors: Opt into strict response validation and specific
                creation/download errors. False keeps the 1.0.6 download/income
                fallbacks and creation-error wrappers.
        """
        self.timezone = timezone
        self.timeout = timeout
        self.max_retries = max_retries
        self.session_file = Path(session_file) if session_file else None
        self.auto_refresh_token = auto_refresh_token
        self.proxy = proxy
        self.verify_ssl = verify_ssl
        self.user_agent = user_agent or self.DEFAULT_USER_AGENT
        self.strict_api_errors = strict_api_errors

        self._device_id = self._generate_device_id()
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expire_at: datetime | None = None
        self._inn: str | None = None
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[bool] | None = None
        self._session_epoch = 0
        self._refresh_on_401_only = False
        self._session_lock = Lock()
        self._pending_session: SessionData | None = None

        if self.session_file:
            self._load_session()

    # ==================== PROPERTIES ====================

    @property
    def is_authenticated(self) -> bool:
        """Check if client is authenticated."""
        return self._access_token is not None

    @property
    def inn(self) -> str | None:
        """Get current user's INN."""
        return self._inn

    @property
    def access_token(self) -> str | None:
        """Get current access token."""
        return self._access_token

    @property
    def refresh_token(self) -> str | None:
        """Get current refresh token."""
        return self._refresh_token

    @property
    def token_expires_at(self) -> datetime | None:
        """Get token expiration time."""
        return self._token_expire_at

    @property
    def device_id(self) -> str:
        """Get device identifier used for API requests."""
        return self._device_id

    @property
    def is_token_expired(self) -> bool:
        """Check if access token is expired or about to expire.

        Returns True if:
        - Token expiration time is unknown (safer to refresh)
        - Token is expired or will expire within TOKEN_REFRESH_MARGIN seconds
        """
        if not self._token_expire_at:
            # Unknown expiration - assume expired to trigger refresh
            return True
        margin = timedelta(seconds=self.TOKEN_REFRESH_MARGIN)
        expire_at = self._token_expire_at
        if expire_at.tzinfo is None:
            expire_at = expire_at.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) + margin >= expire_at

    # ==================== CONTEXT MANAGER ====================

    async def __aenter__(self) -> "MoyNalogClient":
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        await self.close()

    async def close(self) -> None:
        """Close HTTP client and save session."""
        if self._refresh_task is not None and not self._refresh_task.done():
            await asyncio.shield(self._refresh_task)
        async with self._client_lock:
            if self._client:
                await self._client.aclose()
                self._client = None
        await self._save_session_async()

    # ==================== INTERNAL METHODS ====================

    @staticmethod
    def _generate_device_id() -> str:
        """Generate unique device ID (21 characters)."""
        chars = string.ascii_letters + string.digits
        return "".join(secrets.choice(chars) for _ in range(21))

    @staticmethod
    def _parse_datetime(value: str) -> datetime:
        """Parse ISO 8601 datetime string, handling 'Z' suffix for UTC.

        Python 3.11+ supports 'Z' natively, but we support 3.10.
        """
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)

    @staticmethod
    def _normalize_phone(phone: str) -> str:
        """Normalize phone number to 11-digit format starting with 7.

        Args:
            phone: Phone number in various formats

        Returns:
            Normalized 11-digit phone number

        Raises:
            ValidationError: If phone format is invalid
        """
        phone = "".join(c for c in phone if c.isdigit())
        if len(phone) == 10:
            phone = "7" + phone
        if len(phone) != 11 or not phone.startswith("7"):
            raise ValidationError("Phone must be 11 digits starting with 7 (e.g., 79001234567)")
        return phone

    @staticmethod
    def _error_haystack(error: MoyNalogError) -> str:
        """Lowercased message and code of an error, for keyword classification."""
        return f"{error.message} {error.code or ''}".lower()

    @staticmethod
    def _is_service_unavailable_response(
        status_code: int,
        message: str,
        code: str | None,
    ) -> bool:
        """Classify temporary FNS outages without parsing maintenance schedules."""
        if status_code == 503:
            return True
        haystack = f"{message} {code or ''}".lower()
        return (
            ("техническ" in haystack and "работ" in haystack)
            or "maintenance" in haystack
            or "service unavailable" in haystack
            or "service_unavailable" in haystack
            or "временно недоступ" in haystack
        )

    @staticmethod
    def _response_data(response: httpx.Response) -> dict[str, Any] | None:
        """Read a JSON object, leaving malformed bodies for endpoint validation."""
        try:
            data = response.json()
        except (ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    @classmethod
    def _response_error(cls, response: httpx.Response, data: dict[str, Any]) -> MoyNalogError:
        """Classify HTTP errors shared by JSON requests and raw downloads."""
        message = data.get("message") or data.get("exceptionMessage")
        if not isinstance(message, str) or not message:
            message = f"HTTP {response.status_code}"
        code = data.get("code")
        if not isinstance(code, str):
            code = None
        if response.status_code == 401:
            return TokenExpiredError("Access token expired", code=code, response=data)
        if response.status_code == 429:
            return RateLimitError("Rate limit exceeded", code=code, response=data)
        if cls._is_service_unavailable_response(response.status_code, message, code):
            return ServiceUnavailableError(message, code=code, response=data)
        return MoyNalogError(message, code=code, response=data)

    @staticmethod
    def _validate_receipt_uuid(value: str) -> str:
        """Validate a 10-character FNS receipt ID or a legacy UUID.

        Args:
            value: FNS receipt ID or legacy UUID

        Returns:
            Cleaned identifier string

        Raises:
            ValidationError: If the identifier format is invalid
        """
        if not isinstance(value, str):
            raise ValidationError("Receipt ID must be a string")
        value = value.strip()
        if len(value) == 10 and value.isascii() and value.isalnum():
            return value
        try:
            UUID(value)
        except (AttributeError, ValueError) as e:
            raise ValidationError(
                "Receipt ID must be 10 ASCII letters/digits or a valid UUID"
            ) from e
        return value

    async def _retry_delay(self, attempt: int, context: str, error: Exception | None) -> None:
        """Sleep with exponential backoff before next retry."""
        base_delay = min(
            self.RETRY_BASE_DELAY * (2 ** attempt),
            self.RETRY_MAX_DELAY,
        )
        delay = base_delay + secrets.SystemRandom().uniform(0, self.RETRY_JITTER)
        logger.warning("%s (%s, attempt %d/%d), retrying in %.1fs",
                       context, type(error).__name__, attempt + 1, self.max_retries, delay)
        await asyncio.sleep(delay)

    async def _process_auth_result(
        self, data: dict[str, Any], method: str, expected_inn: str | None = None,
    ) -> UserProfile:
        """Store tokens from auth response and return profile."""
        result = AuthResult.model_validate(data)
        profile = result.profile or UserProfile.model_validate(data.get("profile", {}))
        if expected_inn is not None and profile.inn != expected_inn:
            raise AuthenticationError("Login returned a different account")

        self.set_tokens(result.access_token, result.refresh_token, profile.inn, result.token_expire_in)
        self._refresh_on_401_only = result.token_expire_in is None
        epoch = self._session_epoch
        await self._save_session_async()
        self._check_session(epoch)
        logger.info("Authenticated by %s", method)
        return profile

    def _get_tz(self) -> ZoneInfo:
        """Get timezone object."""
        return ZoneInfo(self.timezone)

    def _get_device_info(self) -> dict[str, Any]:
        """Get device info for API requests."""
        return {
            "sourceType": "WEB",
            "sourceDeviceId": self._device_id,
            "appVersion": "1.0.0",
            "metaDetails": {"userAgent": self.user_agent},
        }

    def _get_headers(self, with_auth: bool = False) -> dict[str, str]:
        """Build request headers."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
            "User-Agent": self.user_agent,
            "Referer": "https://lknpd.nalog.ru/",
        }
        if with_auth and self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    def _is_socks_proxy(self) -> bool:
        """Check if proxy is a SOCKS proxy."""
        if not self.proxy:
            return False
        return self.proxy.lower().startswith(("socks4://", "socks5://"))

    @staticmethod
    def _encode_proxy_url(proxy_url: str) -> str:
        """URL-encode username and password in proxy URL if needed."""
        from urllib.parse import quote_from_bytes, unquote_to_bytes, urlparse

        parsed = urlparse(proxy_url)

        if parsed.username is None:
            return proxy_url

        credentials = quote_from_bytes(unquote_to_bytes(parsed.username), safe="")
        if parsed.password is not None:
            credentials += ":" + quote_from_bytes(unquote_to_bytes(parsed.password), safe="")
        authority = parsed.netloc.rsplit("@", 1)[-1]
        return parsed._replace(netloc=f"{credentials}@{authority}").geturl()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None or self._client.is_closed:
            async with self._client_lock:
                if self._client is None or self._client.is_closed:
                    # Building the TLS context reads the certificate bundle from disk.
                    self._client = await asyncio.to_thread(self._create_client)
        return self._client

    def _create_client(self) -> httpx.AsyncClient:
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout),
            "follow_redirects": False,
            "verify": self.verify_ssl,
        }

        if self.proxy:
            # URL-encode credentials in proxy URL
            encoded_proxy = self._encode_proxy_url(self.proxy)

            if self._is_socks_proxy():
                # SOCKS proxy requires httpx-socks
                try:
                    from httpx_socks import (  # type: ignore[import-not-found]
                        AsyncProxyTransport,
                    )
                except ImportError as e:
                    raise ImportError(
                        "SOCKS proxy support requires httpx-socks. "
                        "Install with: pip install moy-nalog-api[socks]"
                    ) from e
                transport = AsyncProxyTransport.from_url(encoded_proxy)
                client_kwargs["transport"] = transport
            else:
                # HTTP/HTTPS proxy - native httpx support
                proxy_arg = "proxy" if "proxy" in inspect.signature(httpx.AsyncClient).parameters else "proxies"
                # ssl_context is only needed for https:// proxy connections
                is_https_proxy = encoded_proxy.lower().startswith("https://")
                if not self.verify_ssl and is_https_proxy:
                    # Create proxy with SSL verification disabled for HTTPS proxy
                    import ssl
                    ssl_context = ssl.create_default_context()
                    ssl_context.check_hostname = False
                    ssl_context.verify_mode = ssl.CERT_NONE
                    client_kwargs[proxy_arg] = httpx.Proxy(
                        url=encoded_proxy,
                        ssl_context=ssl_context,
                    )
                else:
                    client_kwargs[proxy_arg] = encoded_proxy

        return httpx.AsyncClient(**client_kwargs)

    def _check_session(self, epoch: int) -> None:
        if epoch != self._session_epoch:
            raise AuthenticationError("Session changed during the request")

    async def _request(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        with_auth: bool = False,
        api_version: str = "v1",
        _allow_not_found: bool = False,
    ) -> dict[str, Any]:
        response = await self._send(
            method, endpoint, payload, with_auth=with_auth, api_version=api_version,
            allow_not_found=_allow_not_found,
        )
        data = self._response_data(response)
        if data is None and (endpoint == "/cancel" or endpoint.startswith("/receipt/")):
            raise MoyNalogError("Expected a JSON object in the receipt response")
        return data if data is not None else {}

    async def _send(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        *,
        with_auth: bool,
        api_version: str = "v1",
        allow_not_found: bool = False,
        download: bool = False,
    ) -> httpx.Response:
        """Share authentication and retry budgets across JSON and binary requests."""
        epoch = self._session_epoch
        can_refresh = with_auth and self.auto_refresh_token and bool(self._refresh_token)
        if can_refresh and not self._refresh_on_401_only and self.is_token_expired:
            await self._do_refresh_token()
            can_refresh = False

        base_url = self.API_URL_V1 if api_version == "v1" else self.API_URL_V2
        url = f"{base_url}{endpoint}"
        client = await self._get_client()
        last_error: NetworkError | None = None
        creating_receipt = method == "POST" and endpoint == "/income"

        attempt = 0
        while attempt < self.max_retries:
            try:
                self._check_session(epoch)
                token = self._access_token
                headers = self._get_headers(with_auth)
                if method == "GET":
                    response = await client.get(url, headers=headers, params=payload)
                    if 300 <= response.status_code < 400:
                        # Follow only GET redirects that stay on the original HTTPS origin.
                        for _ in range(client.max_redirects):
                            redirect = response.next_request
                            if (
                                redirect is None or redirect.url.scheme != "https"
                                or redirect.url.netloc != response.request.url.netloc
                                or redirect.url.userinfo
                            ):
                                break
                            self._check_session(epoch)
                            response = await client.send(redirect)
                else:
                    response = await client.post(url, headers=headers, json=payload)

                if creating_receipt and epoch != self._session_epoch:
                    raise ReceiptCreationUnknownError(
                        "Session changed after submission. Verify the receipt in the original account.",
                        payload=payload or {},
                    )
                self._check_session(epoch)
                if 200 <= response.status_code < 300:
                    return response
                if response.status_code == 401 and can_refresh:
                    can_refresh = False
                    if token != self._access_token or await self._do_refresh_token():
                        continue
                data = self._response_data(response) or {}
                error = self._response_error(response, data)
                if isinstance(error, (TokenExpiredError, RateLimitError)):
                    raise error
                if creating_receipt and error.code == "receipt.duplication":
                    raise DuplicateReceiptError(
                        error.message, code=error.code, response=data, payload=payload or {},
                    )
                if isinstance(error, ServiceUnavailableError):
                    raise error
                if response.status_code == 404 and allow_not_found:
                    raise _ResourceNotFoundError(error.message, code=error.code, response=data)
                if creating_receipt and not 400 <= response.status_code < 500:
                    raise ReceiptCreationUnknownError(
                        error.message, code=error.code, response=data, payload=payload or {},
                    )
                if not download or response.status_code < 500:
                    raise error
                last_error = NetworkError(f"HTTP {response.status_code}")

            except httpx.TimeoutException as e:
                last_error = NetworkError(f"Request timeout: {e}")
            except httpx.RequestError as e:
                last_error = NetworkError(f"Network error: {e}")
            except MoyNalogError as e:
                if (
                    creating_receipt
                    and last_error is not None
                    and not isinstance(e, ReceiptCreationUnknownError)
                ):
                    raise ReceiptCreationUnknownError(
                        "A previous receipt submission lost its response; reconcile the outcome",
                        code=e.code, response=e.response, payload=payload or {},
                    ) from e
                raise
            except Exception as e:
                logger.error("Unexpected request error (%s)", type(e).__name__)
                if creating_receipt:
                    raise ReceiptCreationUnknownError(
                        "Unexpected receipt creation response; reconcile the outcome",
                        payload=payload or {},
                    ) from e
                raise MoyNalogError(f"Unexpected error: {e}") from e

            if attempt < self.max_retries - 1:
                await self._retry_delay(attempt, "Request failed", last_error)
            attempt += 1

        if last_error is not None:
            raise last_error
        raise NetworkError("Request failed after retries")

    # ==================== SESSION MANAGEMENT ====================

    def _update_session(
        self, access_token: str, refresh_token: str | None, inn: str | None,
        expire_at: datetime | None,
    ) -> None:
        session = SessionData(
            access_token=access_token, refresh_token=refresh_token, inn=inn,
            device_id=self._device_id, token_expire_at=expire_at,
        )
        self._access_token = session.access_token
        self._refresh_token = session.refresh_token
        self._inn = session.inn
        self._token_expire_at = session.token_expire_at
        if self.session_file:
            with self._session_lock:
                self._pending_session = session

    def _save_session(self) -> None:
        """Publish only the latest snapshot, with private permissions from creation."""
        session = self._pending_session
        if not self.session_file or session is None:
            return
        try:
            fd, name = mkstemp(dir=self.session_file.parent, prefix=".moy-nalog-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(session.model_dump_json())
                with self._session_lock:
                    if session is self._pending_session:
                        os.replace(name, self.session_file)
                        self._pending_session = None
                        name = ""
            finally:
                if name:
                    Path(name).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to save session (%s)", type(e).__name__)

    async def _save_session_async(self) -> None:
        if self._pending_session is not None:
            await asyncio.to_thread(self._save_session)

    def _load_session(self) -> bool:
        """Restore a private regular file without following symbolic links."""
        if not self.session_file:
            return False
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(self.session_file, flags), "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or (
                    os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
                ):
                    logger.warning("Ignoring session file with unsafe ownership or permissions")
                    return False
                session = SessionData.model_validate_json(f.read())
            self._access_token = session.access_token
            self._refresh_token = session.refresh_token
            self._inn = session.inn
            self._device_id = session.device_id
            self._token_expire_at = session.token_expire_at
            return True
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as e:
            logger.warning("Failed to load session (%s)", type(e).__name__)
            return False

    def clear_session(self) -> None:
        """Clear current session and delete session file."""
        self._session_epoch += 1
        self._refresh_task = None
        self._access_token = None
        self._refresh_token = None
        self._inn = None
        self._token_expire_at = None
        with self._session_lock:
            self._pending_session = None
            if self.session_file:
                try:
                    self.session_file.unlink(missing_ok=True)
                except OSError as e:
                    logger.warning("Failed to delete session file (%s)", type(e).__name__)

    def set_tokens(
        self,
        access_token: str,
        refresh_token: str | None = None,
        inn: str | None = None,
        expire_at: datetime | None = None,
    ) -> None:
        """Set tokens manually (for session restoration)."""
        self._update_session(access_token, refresh_token, inn, expire_at)
        self._session_epoch += 1
        self._refresh_task = None
        self._refresh_on_401_only = False

    # ==================== AUTHENTICATION ====================

    async def auth_by_password(self, username: str, password: str) -> UserProfile:
        """
        Authenticate by INN and password.

        Phone-number login is not supported by this endpoint — use
        request_sms_code() / auth_by_sms() to sign in by phone.

        Args:
            username: INN (10-12 digits)
            password: Password from nalog.ru

        Returns:
            UserProfile with user information

        Raises:
            InvalidCredentialsError: Wrong username or password
            AuthenticationError: Other auth errors
        """
        username = username.strip()
        if not username:
            raise ValidationError("Username cannot be empty")

        payload = {
            "username": username,
            "password": password,
            "deviceInfo": self._get_device_info(),
        }

        try:
            data = await self._request("POST", "/auth/lkfl", payload)
        except ServiceUnavailableError:
            raise
        except MoyNalogError as e:
            haystack = self._error_haystack(e)
            if "password" in haystack or "credentials" in haystack:
                raise InvalidCredentialsError(e.message, code=e.code, response=e.response) from e
            raise AuthenticationError(e.message, code=e.code, response=e.response) from e

        return await self._process_auth_result(data, "password", username)

    async def request_sms_code(self, phone: str) -> SMSChallenge:
        """
        Step 1: Request SMS verification code.

        Args:
            phone: Phone number (e.g., 79001234567 or +79001234567)

        Returns:
            SMSChallenge with challenge_token for verification

        Raises:
            SMSRateLimitError: Too many SMS requests
            SMSError: Other SMS errors
        """
        phone = self._normalize_phone(phone)

        payload = {
            "phone": phone,
            "requireTpToBeActive": True,
        }

        try:
            data = await self._request("POST", "/auth/challenge/sms/start", payload, api_version="v2")
        except ServiceUnavailableError:
            raise
        except MoyNalogError as e:
            haystack = self._error_haystack(e)
            if "limit" in haystack or "часто" in haystack:
                raise SMSRateLimitError(e.message, code=e.code, response=e.response) from e
            raise SMSError(e.message, code=e.code, response=e.response) from e

        return SMSChallenge.model_validate(data)

    async def auth_by_sms(self, phone: str, challenge_token: str, code: str) -> UserProfile:
        """
        Step 2: Verify SMS code and authenticate.

        Args:
            phone: Phone number (same as in request_sms_code)
            challenge_token: Token from request_sms_code()
            code: 6-digit code from SMS

        Returns:
            UserProfile with user information

        Raises:
            InvalidSMSCodeError: Wrong verification code
            SMSError: Other SMS errors
        """
        phone = self._normalize_phone(phone)
        code = code.strip()

        if not code.isdigit() or len(code) != 6:
            raise ValidationError("SMS code must be 6 digits")

        payload = {
            "phone": phone,
            "code": code,
            "challengeToken": challenge_token,
            "deviceInfo": self._get_device_info(),
        }

        try:
            # Note: start uses v2, but verify uses v1 (API quirk)
            data = await self._request("POST", "/auth/challenge/sms/verify", payload, api_version="v1")
        except ServiceUnavailableError:
            raise
        except MoyNalogError as e:
            haystack = self._error_haystack(e)
            if "code" in haystack or "код" in haystack:
                raise InvalidSMSCodeError(e.message, code=e.code, response=e.response) from e
            raise SMSError(e.message, code=e.code, response=e.response) from e

        return await self._process_auth_result(data, "SMS")

    async def _do_refresh_token(self) -> bool:
        """Share an in-flight refresh without cancelling it when one caller leaves."""
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_tokens(self._session_epoch))
        return await asyncio.shield(self._refresh_task)

    async def _refresh_tokens(self, epoch: int) -> bool:
        """Refresh access token using refresh token."""
        if not self._refresh_token or epoch != self._session_epoch:
            return False

        payload = {
            "deviceInfo": self._get_device_info(),
            "refreshToken": self._refresh_token,
        }

        try:
            data = await self._request("POST", "/auth/token", payload)
            if epoch != self._session_epoch:
                return False
            result = AuthResult.model_validate(data)
            if result.profile and self._inn and result.profile.inn != self._inn:
                logger.warning("Token refresh returned a different account")
                return False
            self._update_session(
                result.access_token, result.refresh_token or self._refresh_token,
                self._inn, result.token_expire_in,
            )
            self._refresh_on_401_only = result.token_expire_in is None
            await self._save_session_async()
            return epoch == self._session_epoch
        except ServiceUnavailableError:
            logger.warning("Token refresh skipped because FNS is temporarily unavailable")
            return False
        except (httpx.HTTPError, MoyNalogError, ModelValidationError) as e:
            logger.warning("Failed to refresh token (%s)", type(e).__name__)
            return False

    async def refresh_access_token(self) -> bool:
        """
        Manually refresh access token.

        Returns:
            True if refresh successful
        """
        return await self._do_refresh_token()

    # ==================== RECEIPTS ====================

    async def create_receipt(
        self,
        name: str,
        amount: Decimal | float | int,
        quantity: int = 1,
        client: Client | None = None,
        payment_type: PaymentType = PaymentType.CASH,
        operation_time: datetime | None = None,
    ) -> Receipt:
        """
        Create receipt with single item.

        Args:
            name: Service/product name
            amount: Amount in rubles
            quantity: Quantity (default 1)
            client: Client information
            payment_type: Payment type (CASH or WIRE)
            operation_time: Operation time (default: current)

        Returns:
            Receipt with print_url and json_url

        Raises:
            DuplicateReceiptError: FNS reported a duplicate; outcome is unconfirmed
            ReceiptCreationUnknownError: Creation may have succeeded
            ReceiptError: Receipt creation failed
            AuthenticationError: Not authenticated
        """
        item = ServiceItem(name=name, amount=amount, quantity=quantity)
        return await self.create_receipt_multi([item], client, payment_type, operation_time)

    async def create_receipt_multi(
        self,
        items: list[ServiceItem],
        client: Client | None = None,
        payment_type: PaymentType = PaymentType.CASH,
        operation_time: datetime | None = None,
    ) -> Receipt:
        """
        Create receipt with multiple items.

        Args:
            items: List of ServiceItem
            client: Client information
            payment_type: Payment type
            operation_time: Operation time

        Returns:
            Receipt with print_url and json_url

        Raises:
            DuplicateReceiptError: FNS reported a duplicate; outcome is unconfirmed
            ReceiptCreationUnknownError: Creation may have succeeded
            ReceiptError: Receipt creation failed
        """
        if not self.is_authenticated or not self._inn:
            raise AuthenticationError("Not authenticated (INN unknown)")

        if not items:
            raise ValidationError("Items list cannot be empty")

        total_amount = sum(item.total for item in items)

        tz = self._get_tz()
        now = datetime.now(tz)
        op_time_dt = (operation_time or now).astimezone(tz)
        req_time_dt = now

        client_data = (client or Client()).to_api_dict()

        # Build once: retries must preserve operationTime, requestTime, and line items.
        payload = {
            "operationTime": op_time_dt.isoformat(),
            "requestTime": req_time_dt.isoformat(),
            "services": [item.to_api_dict() for item in items],
            "totalAmount": str(total_amount),
            "client": client_data,
            "paymentType": payment_type.value,
            "ignoreMaxTotalIncomeRestriction": False,
        }

        try:
            data = await self._request("POST", "/income", payload, with_auth=True)
        except (ReceiptCreationUnknownError, ServiceUnavailableError):
            raise
        except (AuthenticationError, RateLimitError) as e:
            if self.strict_api_errors:
                raise
            raise ReceiptError(e.message, code=e.code, response=e.response) from e
        except NetworkError as e:
            raise ReceiptCreationUnknownError(
                "Receipt creation response was not received; reconcile before submitting again",
                code=e.code, response=e.response, payload=payload,
            ) from e
        except MoyNalogError as e:
            if e.code == "receipt.duplication":
                raise DuplicateReceiptError(
                    e.message, code=e.code, response=e.response, payload=payload,
                ) from e
            raise ReceiptError(e.message, code=e.code, response=e.response) from e

        try:
            receipt_uuid = self._validate_receipt_uuid(data.get("approvedReceiptUuid", ""))
        except ValidationError as e:
            raise ReceiptCreationUnknownError(
                "Invalid receipt ID in response. Verify the original submission before retrying.",
                response=data, payload=payload,
            ) from e

        receipt = Receipt(
            uuid=receipt_uuid,
            total_amount=total_amount,
            operation_time=op_time_dt,
            request_time=req_time_dt,
            payment_type=payment_type.value,
            services=payload["services"],
        )
        receipt.print_url = f"{self.API_URL_V1}/receipt/{self._inn}/{receipt_uuid}/print"
        receipt.json_url = f"{self.API_URL_V1}/receipt/{self._inn}/{receipt_uuid}/json"

        logger.info("Receipt created")
        return receipt

    async def find_receipt_candidates(self, payload: dict[str, Any]) -> list[Receipt]:
        """Find active candidates via get_incomes() for an uncertain creation payload.

        Scan all pages for the operation's UTC date and compare operation time,
        total, payment type, and line items. Reject a conflicting income type
        when supplied by FNS. Candidates require buyer/business-record review;
        even an empty result does not establish that creation failed.

        Args:
            payload: Original payload from ReceiptCreationUnknownError (or its
                DuplicateReceiptError subclass), used with the same tax account

        Raises:
            ValidationError: Invalid creation payload
            MoyNalogError: Lookup failed or pagination is incomplete
        """
        try:
            time_value = payload["operationTime"]
            if not isinstance(time_value, str):
                raise ValueError("operationTime must be an ISO 8601 string")
            operation_time = self._parse_datetime(time_value)
            if operation_time.utcoffset() is None:
                raise ValueError("operationTime must include a timezone")
            total = Decimal(payload["totalAmount"])
            services = [ServiceItem.model_validate(item) for item in payload["services"]]
            if not services or total != sum(item.total for item in services):
                raise ValueError("totalAmount must equal the line item total")
            payment_type = PaymentType(payload["paymentType"]).value
            buyer = Client.model_validate(payload["client"])
        except (KeyError, TypeError, ValueError, InvalidOperation) as e:
            raise ValidationError("Invalid receipt creation payload") from e

        date = operation_time.astimezone(timezone.utc)
        candidates: dict[str, Receipt] = {}
        offset = 0
        expected_total: int | None = None
        while True:
            try:
                incomes = await self.get_incomes(from_date=date, to_date=date, offset=offset)
            except ModelValidationError as e:
                raise MoyNalogError("Invalid income list response") from e
            if "items" not in incomes.model_fields_set:
                raise MoyNalogError("Invalid income list response: expected a content list")
            next_offset = offset + len(incomes.items)
            if expected_total is None:
                expected_total = incomes.total
            if (
                ("offset" in incomes.model_fields_set and incomes.offset != offset)
                or (incomes.has_more and (not incomes.items or incomes.offset != offset))
                or (incomes.total is not None and incomes.total != expected_total)
                or (expected_total is not None and (
                    next_offset > expected_total or incomes.has_more != (next_offset < expected_total)
                ))
            ):
                raise ReceiptCreationUnknownError(
                    "Inconsistent income pagination. Receipt creation remains unconfirmed.",
                    payload=payload,
                )
            for receipt in incomes.items:
                if (
                    receipt.is_cancelled
                    or receipt.operation_time != operation_time
                    or receipt.total_amount != total
                    or receipt.payment_type != payment_type
                    or receipt.income_type not in (None, buyer.income_type.value)
                ):
                    continue
                try:
                    actual_services = [ServiceItem.model_validate(item) for item in receipt.services]
                except (TypeError, ValueError, InvalidOperation):
                    continue
                if actual_services == services:
                    candidates[receipt.uuid] = receipt

            if not incomes.has_more:
                return list(candidates.values())
            offset = next_offset

    async def cancel_receipt(
        self,
        receipt_uuid: str,
        reason: CancelReason = CancelReason.REFUND,
        operation_time: datetime | None = None,
    ) -> Receipt:
        """
        Cancel (void) a receipt.

        Args:
            receipt_uuid: FNS receipt ID or legacy UUID to cancel
            reason: Cancellation reason (REFUND or MISTAKE)
            operation_time: Cancellation time

        Returns:
            Cancelled receipt

        Raises:
            ReceiptError: Cancellation failed
        """
        if not self.is_authenticated:
            raise AuthenticationError("Not authenticated")

        receipt_uuid = self._validate_receipt_uuid(receipt_uuid)

        tz = self._get_tz()
        op_time = (operation_time or datetime.now(tz)).astimezone(tz).isoformat()
        req_time = datetime.now(tz).isoformat()

        payload = {
            "operationTime": op_time,
            "requestTime": req_time,
            "comment": reason.value,
            "receiptUuid": receipt_uuid,
            "partnerCode": None,
        }

        try:
            data = await self._request("POST", "/cancel", payload, with_auth=True)
        except ServiceUnavailableError:
            raise
        except MoyNalogError as e:
            if self.strict_api_errors and isinstance(e, (AuthenticationError, RateLimitError, NetworkError)):
                raise
            raise ReceiptError(e.message, code=e.code, response=e.response) from e

        returned_id = data.get("approvedReceiptUuid", data.get("receiptUuid", receipt_uuid))
        if returned_id != receipt_uuid:
            try:
                same_id = len(receipt_uuid) != 10 and UUID(receipt_uuid) == UUID(returned_id)
            except (ValueError, AttributeError, TypeError):
                same_id = False
            if not same_id:
                raise ReceiptError("Cancellation response refers to a different receipt")
        if data.get("error") or data.get("success") is False or (
            data.get("code") and not data.get("cancellationInfo") and not data.get("success")
        ):
            raise ReceiptError("Cancellation was not confirmed", response=data)

        receipt = Receipt.model_validate({
            "totalAmount": "0",
            **data,
            "approvedReceiptUuid": receipt_uuid,
            "cancellationInfo": data.get("cancellationInfo") or {
                "operationTime": op_time,
                "comment": reason.value,
            },
        })

        logger.info("Receipt cancelled")
        return receipt

    async def get_receipt(self, receipt_uuid: str) -> dict[str, Any] | None:
        """
        Get receipt data as JSON.

        Args:
            receipt_uuid: FNS receipt ID or legacy UUID

        Returns:
            Receipt data dict, or None when the receipt is not found

        Raises:
            AuthenticationError: If not authenticated
            ValidationError: If receipt_uuid is invalid
            MoyNalogError: On other API failures
        """
        if not self.is_authenticated or not self._inn:
            raise AuthenticationError("Not authenticated")

        receipt_uuid = self._validate_receipt_uuid(receipt_uuid)

        try:
            return await self._request(
                "GET",
                f"/receipt/{self._inn}/{receipt_uuid}/json",
                with_auth=True,
                _allow_not_found=True,
            )
        except _ResourceNotFoundError:
            return None

    def get_receipt_print_url(self, receipt_uuid: str) -> str:
        """Get URL for printable receipt form.

        Args:
            receipt_uuid: FNS receipt ID or legacy UUID

        Returns:
            URL string for printable receipt

        Raises:
            AuthenticationError: If not authenticated
            ValidationError: If receipt_uuid is invalid
        """
        if not self._inn:
            raise AuthenticationError("Not authenticated (INN unknown)")
        receipt_uuid = self._validate_receipt_uuid(receipt_uuid)
        return f"{self.API_URL_V1}/receipt/{self._inn}/{receipt_uuid}/print"

    async def download_receipt_raw(
        self,
        receipt_uuid: str,
        format: str = "json",
    ) -> bytes | None:
        """
        Download receipt in specified format with retry logic.

        Args:
            receipt_uuid: FNS receipt ID or legacy UUID
            format: Output format - "json" or "print" (default: "json")

        Returns:
            Raw bytes, or None on HTTP 404 or exhausted network/server retries

        Raises:
            AuthenticationError: If not authenticated
            ValidationError: If format is invalid
            MoyNalogError: On non-retryable API failures
        """
        if not self.is_authenticated or not self._inn:
            raise AuthenticationError("Not authenticated")

        receipt_uuid = self._validate_receipt_uuid(receipt_uuid)

        if format not in ("json", "print"):
            raise ValidationError("Format must be 'json' or 'print'")

        endpoint = f"/receipt/{self._inn}/{receipt_uuid}/{format}"
        try:
            response = await self._send(
                "GET", endpoint, with_auth=True, allow_not_found=True, download=True,
            )
        except (_ResourceNotFoundError, NetworkError):
            return None
        except MoyNalogError as e:
            if type(e) is MoyNalogError and not self.strict_api_errors:
                return None
            raise
        return response.content if response.status_code == 200 else None

    # ==================== INCOMES ====================

    async def get_incomes(
        self,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        offset: int = 0,
        limit: int = 50,
        sort_by: str = "operation_time:desc",
    ) -> IncomeList:
        """
        Get list of incomes (receipts) with pagination.

        Args:
            from_date: Start date filter
            to_date: End date filter
            offset: Pagination offset
            limit: Page size (max 50)
            sort_by: Sort order

        Returns:
            IncomeList with items and pagination info
        """
        if not self.is_authenticated:
            raise AuthenticationError("Not authenticated")

        if offset < 0 or limit <= 0:
            raise ValidationError("Offset must be non-negative and limit must be positive")
        if from_date and to_date and from_date.date() > to_date.date():
            raise ValidationError("Start date must not be after end date")

        params = {
            "offset": offset,
            "limit": min(limit, 50),
            "sortBy": sort_by,
        }

        if from_date:
            params["from"] = from_date.strftime("%Y-%m-%dT00:00:00.000Z")
        if to_date:
            params["to"] = to_date.strftime("%Y-%m-%dT23:59:59.999Z")

        data = await self._request("GET", "/incomes", params, with_auth=True)
        try:
            incomes = IncomeList.model_validate(data)
        except ModelValidationError as e:
            if not self.strict_api_errors:
                raise
            raise MoyNalogError("Invalid income list response", response=data) from e
        if self.strict_api_errors and "items" not in incomes.model_fields_set:
            raise MoyNalogError("Invalid income list response: expected a content list", response=data)
        return incomes

    # ==================== USER ====================

    async def get_user_profile(self) -> UserProfile:
        """
        Get current user's profile information.

        Returns:
            UserProfile with user data
        """
        if not self.is_authenticated:
            raise AuthenticationError("Not authenticated")

        data = await self._request("GET", "/user", with_auth=True)
        profile = UserProfile.model_validate(data)
        if self._inn and profile.inn != self._inn:
            raise AuthenticationError("Profile belongs to a different account")
        if not self._inn and self._access_token:
            self._update_session(
                self._access_token, self._refresh_token, profile.inn, self._token_expire_at,
            )
        return profile


# ==================== SYNC WRAPPER ====================

class MoyNalogClientSync:
    """
    Synchronous wrapper for MoyNalogClient.

    For use in non-async code. Creates an event loop internally.
    Do not use from within async code - use MoyNalogClient directly instead.

    This class is NOT thread-safe. Each thread should create its own instance.

    Accepts all the same arguments as MoyNalogClient, including proxy support.

    Example:
        client = MoyNalogClientSync()
        client.auth_by_password("1234567890", "password")
        receipt = client.create_receipt("Service", Decimal("1000"))
        client.close()

    Example with context manager:
        with MoyNalogClientSync() as client:
            client.auth_by_password("1234567890", "password")
            receipt = client.create_receipt("Service", Decimal("1000"))

    Example with proxy:
        client = MoyNalogClientSync(proxy="http://proxy.example.com:8080")
        client.auth_by_password("1234567890", "password")
    """

    def __init__(self, **kwargs: Any) -> None:
        self._client = MoyNalogClient(**kwargs)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        if self._closed:
            raise RuntimeError("Client is closed")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is None or self._loop.is_closed():
                self._loop = asyncio.new_event_loop()
            return self._loop
        raise RuntimeError("MoyNalogClientSync cannot be used from async code. Use MoyNalogClient instead.")

    def _run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        try:
            loop = self._get_loop()
        except RuntimeError:
            coro.close()
            raise
        return loop.run_until_complete(coro)

    def close(self) -> None:
        """Close the client and release resources."""
        if self._closed:
            return
        if self._loop and not self._loop.is_closed():
            self._run(self._client.close())
            self._loop.close()
        else:
            self._client._save_session()
        self._closed = True
        self._loop = None

    def __del__(self) -> None:
        """Ensure resources are cleaned up."""
        with suppress(Exception):
            self.close()

    def __enter__(self) -> "MoyNalogClientSync":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def is_authenticated(self) -> bool:
        return self._client.is_authenticated

    @property
    def inn(self) -> str | None:
        return self._client.inn

    @property
    def access_token(self) -> str | None:
        return self._client.access_token

    @property
    def refresh_token(self) -> str | None:
        return self._client.refresh_token

    @property
    def token_expires_at(self) -> datetime | None:
        return self._client.token_expires_at

    @property
    def is_token_expired(self) -> bool:
        return self._client.is_token_expired

    @property
    def device_id(self) -> str:
        """Get device identifier used for API requests."""
        return self._client.device_id

    def set_tokens(
        self,
        access_token: str,
        refresh_token: str | None = None,
        inn: str | None = None,
        expire_at: datetime | None = None,
    ) -> None:
        self._client.set_tokens(access_token, refresh_token, inn, expire_at)

    def auth_by_password(self, username: str, password: str) -> UserProfile:
        return self._run(self._client.auth_by_password(username, password))

    def request_sms_code(self, phone: str) -> SMSChallenge:
        return self._run(self._client.request_sms_code(phone))

    def auth_by_sms(self, phone: str, challenge_token: str, code: str) -> UserProfile:
        return self._run(self._client.auth_by_sms(phone, challenge_token, code))

    def create_receipt(self, name: str, amount: Decimal | float | int, **kwargs: Any) -> Receipt:
        return self._run(self._client.create_receipt(name, amount, **kwargs))

    def create_receipt_multi(self, items: list[ServiceItem], **kwargs: Any) -> Receipt:
        return self._run(self._client.create_receipt_multi(items, **kwargs))

    def find_receipt_candidates(self, payload: dict[str, Any]) -> list[Receipt]:
        return self._run(self._client.find_receipt_candidates(payload))

    def cancel_receipt(self, receipt_uuid: str, **kwargs: Any) -> Receipt:
        return self._run(self._client.cancel_receipt(receipt_uuid, **kwargs))

    def get_receipt(self, receipt_uuid: str) -> dict[str, Any] | None:
        return self._run(self._client.get_receipt(receipt_uuid))

    def get_receipt_print_url(self, receipt_uuid: str) -> str:
        return self._client.get_receipt_print_url(receipt_uuid)

    def download_receipt_raw(self, receipt_uuid: str, format: str = "json") -> bytes | None:
        return self._run(self._client.download_receipt_raw(receipt_uuid, format))

    def get_incomes(self, **kwargs: Any) -> IncomeList:
        return self._run(self._client.get_incomes(**kwargs))

    def get_user_profile(self) -> UserProfile:
        return self._run(self._client.get_user_profile())

    def refresh_access_token(self) -> bool:
        return self._run(self._client.refresh_access_token())

    def clear_session(self) -> None:
        self._client.clear_session()
