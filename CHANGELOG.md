# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- Stop pending requests from switching accounts after login, token replacement or session clearing.
- Block POST redirects and restrict GET redirects to the same HTTPS host and port.
- Replace session files atomically, reject unsafe file permissions on POSIX and prevent pending writes from restoring a cleared session.
- Hide tokens in model representations and remove account and receipt details from client logs.

### Fixed
- Reuse tokens issued without an expiry until a `401` in the current session. Skip redundant session writes on close.
- Build the HTTP client off the event loop and share it across concurrent requests.
- Validate receipt IDs, cancellation responses, pagination and changes to receipt inputs. Preserve specific cancellation errors in strict mode.
- Check the saved account in the async example. Stop creating test receipts on uncertain submissions and check both download formats on the first receipt.

### Documentation
- Restyled both READMEs with kirodev.eu branding and section navigation

## [1.1.0] - 2026-09-28

### Added
- Optional `strict_api_errors=True` on both clients for strict income validation, explicit download failures, and specific authentication/rate-limit errors during creation
- `DuplicateReceiptError` for `receipt.duplication` and its parent `ReceiptCreationUnknownError` for uncertain receipt creation; both retain a copy of the original payload and remain catchable as `ReceiptError`
- Async and sync `find_receipt_candidates()` methods to compare the saved payload with paginated `get_incomes()` results without confirming or resubmitting a receipt

### Fixed
- A `401` refresh-and-replay no longer consumes a network attempt, including with `max_retries=1` and after a prior timeout
- Concurrent operations share one in-flight token refresh, and a late `401` reuses an already refreshed token; cancelling one caller does not cancel the shared refresh
- Authentication validates the profile before changing session tokens or the stored INN
- Cancelled receipts now report `is_cancelled=True`, retain server fields, and use the submitted cancellation reason/time when details are absent
- Receipt candidate lookup rejects malformed income-list responses in both modes; direct `get_incomes()` enables this check with `strict_api_errors=True`
- Raw downloads stop retrying permanent `4xx` failures; the default still returns `None`, while strict mode raises the API error. Authentication, rate-limit, and maintenance errors keep their existing behavior
- Proxy credentials avoid double encoding, IPv6 proxy hosts retain their brackets, and native proxies work with the declared minimum HTTPX 0.25.0
- Lost creation responses, unusable success responses, and unclassified server failures now report an unknown outcome; a later API rejection cannot erase uncertainty from an earlier lost response
- Creation retries retain the original timestamps and line items; returned receipt items also use the submitted payload if the caller changes input objects while awaiting a response
- Receipt reads, downloads, print URLs, and cancellation accept 10-character FNS IDs containing ASCII letters/digits as well as legacy UUIDs
- Creation retains the 1.0.6 `ReceiptError` wrapper for server authentication/rate-limit failures by default; strict mode exposes the specific error when no earlier response was lost
- An in-flight refresh cannot overwrite a cleared or replaced session
- JSON requests and raw downloads share HTTP error classification for malformed error bodies

### Compatibility
- Existing constructor arguments, methods, exports, model fields, and session-file format remain available; the new strict error policy is disabled by default
- Runtime requirements remain Python 3.10+, `httpx>=0.25.0`, and `pydantic>=2.0.0`; SOCKS remains optional

### Documentation
- Documented strict-mode migration, duplicate handling, payload retention, and candidate review in both READMEs

## [1.0.6] - 2026-07-20

### Added
- Added public `ServiceUnavailableError` for HTTP 503 responses and known temporary FNS maintenance responses

### Changed
- Token refresh now logs planned service unavailability separately, preserves the current session tokens, and keeps the existing `False` return value
- Temporary service-unavailability responses are not retried with the short network backoff

### Fixed
- Receipt identifiers are now validated as UUIDs before receipt requests are sent
- `get_receipt()` now returns `None` only for HTTP 404; other API failures propagate as typed exceptions
- The live integration tester now requests an INN for password authentication and always attempts receipt cleanup in full mode
- Source distributions no longer include checkout-local tooling, reports, or the untracked Conda recipe

### Documentation
- Corrected the printable receipt format, documented session/token management, and clarified the integration test modes and real-account side effects in both READMEs

> Note: callers that relied on `get_receipt()` returning `None` for non-404 API failures must now handle the corresponding exception.

## [1.0.5] - 2026-05-30

### Security
- Session files are now written with owner-only permissions (`0o600`) instead of inheriting the process umask, so other local users can no longer read stored access/refresh tokens and INN

### Fixed
- `download_receipt_raw()` now refreshes the token on a `401` and raises `RateLimitError` on `429`, instead of silently returning `None` when the access token has expired
- `get_receipt()` no longer hides `RateLimitError`, `TokenExpiredError`, and `AuthenticationError` behind a `None` result; other API errors still return `None` in this release
- `create_receipt()` / `create_receipt_multi()` raise `AuthenticationError` when the INN is unknown instead of building receipt URLs containing `None`
- Authentication errors are classified by the API message and error code rather than the formatted exception string, avoiding false keyword matches

### Changed
- A `401` during a request triggers a single token refresh inside the retry loop instead of a recursive call, keeping one shared retry budget
- Unexpected (non-network) errors raised inside the request loop now propagate immediately with their original traceback instead of being retried
- `refresh_access_token()` only treats network/API failures as a failed refresh; unexpected programming errors now propagate
- Session writes triggered from async methods are offloaded to a thread executor to avoid blocking the event loop
- The synchronous client's async-context detection no longer depends on matching a CPython runtime error message

### Removed
- Unused internal `_get_current_time` helper

### Documentation
- Clarified that password authentication requires an INN; phone-number login goes through the SMS flow (`request_sms_code()` / `auth_by_sms()`)

> Note: the `get_receipt()` and `download_receipt_raw()` changes alter observable behavior — they now raise on auth/rate-limit errors where earlier versions returned `None`. Callers that relied on `None` for those cases should handle the exceptions.

## [1.0.4] - 2026-01-16

### Added
- New `device_id` property on both `MoyNalogClient` and `MoyNalogClientSync` for accessing the device identifier
- New `download_receipt_raw()` method for downloading receipt as raw bytes with retry support
- New `user_agent` parameter to customize User-Agent header in requests

### Changed
- Improved sync client cleanup with `__del__` method and `_closed` flag to prevent resource leaks
- Better error handling: safe JSON parsing and rejection of empty receipt IDs
- Internal refactoring: extracted `_normalize_phone`, `_parse_datetime`, `_validate_receipt_uuid` helper methods

## [1.0.3] - 2025-12-26

### Fixed
- `is_token_expired` now returns `True` when token expiration time is unknown (previously returned `False`, which could cause `TokenExpiredError` on requests with stale tokens)
- Added automatic retry with token refresh on 401 responses - if server returns 401, client will attempt to refresh the token and retry the request once before raising `TokenExpiredError`

### Changed
- Token refresh is now more aggressive: tokens with unknown expiration time are treated as expired to ensure proactive refresh

## [1.0.2] - 2025-12-15

### Added
- Proxy server support for all API requests
  - HTTP/HTTPS proxy (works out of the box)
  - SOCKS4/SOCKS5 proxy (requires `pip install moy-nalog-api[socks]`)
  - Proxy authentication support (user:password in URL)
- New `proxy` parameter in `MoyNalogClient` and `MoyNalogClientSync`
- New optional dependency `[socks]` for SOCKS proxy support (httpx-socks)

## [1.0.1] - 2025-12-14

### Fixed
- README cross-links for PyPI display
- Missing properties and methods in sync client

## [1.0.0] - 2025-12-14

### Added
- Initial release
- Async client (`MoyNalogClient`) with httpx
- Sync wrapper (`MoyNalogClientSync`) for non-async code
- Password authentication via nalog.ru credentials
- SMS authentication (request code + verify)
- Automatic token refresh before expiration
- Session persistence to JSON file
- Retry with exponential backoff
- Full Pydantic v2 validation
- Receipt creation (single and multiple items)
- Receipt cancellation with reason (refund/mistake)
- Income list with pagination and filtering
- User profile retrieval
- All client types support (individual, legal entity, foreign)
- Payment types (cash, wire transfer)
- Complete type hints (mypy compatible)
- Comprehensive documentation in English and Russian
