"""Weft facilitator client.

Wire types and HTTP encoding come from the upstream ``x402`` package. This
module adds Weft URL resolution, path-keyed auth headers, and the settlement
unavailable classification.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from x402.http import HTTPFacilitatorClient
from x402.schemas import PaymentPayload, PaymentRequirements, SettleResponse, SupportedResponse
from x402.schemas.errors import SettleError
from x402.schemas.v1 import PaymentPayloadV1, PaymentRequirementsV1

from .settlement import FACILITATOR_UNAVAILABLE_ERROR, SETTLEMENT_HTTP_METHOD

X402_FACILITATOR_URL = "https://x402.weft.network"
X402_FACILITATOR_URL_ENV = "X402_FACILITATOR_URL"
PATH_KEYS = ("verify", "settle", "supported", "bazaar")

CreateAuthHeaders = Callable[[], Mapping[str, Mapping[str, str]]]
WeftFacilitatorConfig = dict[str, Any]


class FacilitatorUnavailableError(Exception):
    """Raised when settle cannot credit the seller because the facilitator is down."""

    def __init__(self) -> None:
        super().__init__(FACILITATOR_UNAVAILABLE_ERROR)


_UNSAFE_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_IPV4_OCTET = re.compile(r"0|[1-9][0-9]{0,2}")


def _is_loopback_host(host: str) -> bool:
    """True for the hosts plain ``http://`` may reach: localhost, 127.0.0.0/8, ::1."""

    if host in ("localhost", "::1"):
        return True
    octets = host.split(".")
    return (
        len(octets) == 4
        and octets[0] == "127"
        and all(_IPV4_OCTET.fullmatch(octet) and int(octet) <= 255 for octet in octets)
    )


def validate_url(url: str) -> None:
    """Refuse a URL that the API key must not be sent to.

    The URL must use ``https://``. Plain ``http://`` is allowed only for
    loopback hosts, for local development. Callers validate before they build
    a client, so a refused URL never receives a request.
    """

    if not url or url.strip() == "":
        raise ValueError("Invalid URL: URL cannot be empty")

    scheme = host = ""
    if not _UNSAFE_URL_CHARS.search(url):
        try:
            parts = urlsplit(url)
            scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
        except ValueError:
            pass
    if scheme not in ("http", "https") or not host:
        raise ValueError(
            "Invalid URL format: URL must start with http:// or https:// and name a host, "
            f"got: {url}"
        )

    if scheme == "http" and not _is_loopback_host(host):
        raise ValueError(
            "Insecure URL: use https://. Plain http:// is allowed only for "
            f"localhost, 127.0.0.0/8 and ::1, got host: {host}"
        )


def resolve_url(config: WeftFacilitatorConfig | None = None) -> str:
    """Resolve the facilitator URL: config, then env, then the Weft default."""

    if config and config.get("url"):
        url = config["url"]
        return url if isinstance(url, str) else str(url)
    env_url = os.environ.get(X402_FACILITATOR_URL_ENV)
    if env_url:
        return env_url
    return X402_FACILITATOR_URL


def _is_header_object(value: object) -> bool:
    return isinstance(value, dict)


def assert_path_keyed_auth_headers(headers: Mapping[str, Any]) -> None:
    """Reject a flat headers object the way ``@x402/core`` itself would."""

    has_path_key = any(_is_header_object(headers.get(key)) for key in PATH_KEYS)
    looks_flat = not has_path_key and any(
        not _is_header_object(value) for value in headers.values()
    )
    if looks_flat:
        raise ValueError(
            "createAuthHeaders must return an object keyed by facilitator path, "
            'e.g. { verify: { Authorization: "..." }, settle: { ... }, '
            "supported: { ... } }, but received a flat headers object."
        )


def merge_seller_wins(
    derived: Mapping[str, str],
    seller: Mapping[str, str] | None,
) -> dict[str, str]:
    """Merge headers. A seller header replaces any derived header of the same name."""

    merged = dict(derived)
    for name, value in (seller or {}).items():
        for existing in list(merged):
            if existing.lower() == name.lower():
                del merged[existing]
        merged[name] = value
    return merged


def _seller_create_headers(config: WeftFacilitatorConfig | None) -> CreateAuthHeaders | None:
    if not config:
        return None
    seller = config.get("create_auth_headers", config.get("create_headers"))
    if seller is None:
        return None
    if not callable(seller):
        raise TypeError("create_auth_headers must be a callable")
    if _is_async_callable(seller):
        raise TypeError(
            "create_auth_headers must be synchronous; "
            "the installed x402 package resolves facilitator auth headers synchronously"
        )
    return cast(CreateAuthHeaders, seller)


def _is_async_callable(seller: Callable[..., Any]) -> bool:
    if inspect.iscoroutinefunction(seller):
        return True
    call = getattr(type(seller), "__call__", None)
    return inspect.iscoroutinefunction(call)


def _merged_create_headers(
    seller: CreateAuthHeaders | None,
    weft_auth_headers: Mapping[str, Mapping[str, str]] | None,
) -> CreateAuthHeaders | None:
    derived = {
        path: dict(headers) for path, headers in (weft_auth_headers or {}).items() if headers
    }
    if not derived and seller is None:
        return None

    def create_headers() -> dict[str, dict[str, str]]:
        raw = seller() if seller is not None else None
        if inspect.iscoroutine(raw):
            raw.close()
            raise TypeError(
                "create_auth_headers must be synchronous; "
                "the installed x402 package resolves facilitator auth headers synchronously"
            )
        if raw is not None and not isinstance(raw, Mapping):
            raise TypeError("createAuthHeaders must return an object")
        seller_headers = dict(raw) if raw else None
        if seller_headers:
            assert_path_keyed_auth_headers(seller_headers)
        merged: dict[str, dict[str, str]] = {
            path: dict(value)
            for path, value in (seller_headers or {}).items()
            if isinstance(value, Mapping)
        }
        for path, headers in derived.items():
            current = seller_headers.get(path) if seller_headers else None
            seller_path = dict(current) if isinstance(current, Mapping) else None
            merged[path] = merge_seller_wins(headers, seller_path)
        return merged

    return create_headers


# x402 2.31 drops the HTTP status when converting structured errors to
# SettleError. Keep it local to the current settle, even on a shared client.
_settle_status: ContextVar[int | None] = ContextVar("weft_settle_status", default=None)


async def _record_settle_status(response: httpx.Response) -> None:
    if _settle_status.get() is not None:
        _settle_status.set(response.status_code)


def _settle_failure(error: ValueError) -> Exception | None:
    """Reclassify a 503 settle the way the TypeScript client does."""

    message = str(error)
    prefix = "Facilitator settle failed ("
    if not message.startswith(prefix):
        return None
    status_text, _, body = message[len(prefix) :].partition(")")
    if status_text != "503" or not body.startswith(":"):
        return None
    payload = body[1:].strip()
    parsed: object
    try:
        parsed = json.loads(payload) if payload else None
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or "success" not in parsed:
        return None
    reason = parsed.get("errorReason", parsed.get("error_reason"))
    transaction = parsed.get("transaction")
    if reason == "settlement_pending" and transaction:
        return SettleError(
            "settlement_pending",
            parsed.get("errorMessage", parsed.get("error_message")),
            str(transaction),
            parsed.get("payer"),
        )
    return FacilitatorUnavailableError()


# /supported is also the identity handshake: a call with a valid key makes the
# facilitator record an sdk_handshake. A seller that builds the middleware per
# request would otherwise handshake per request, so the result is shared per
# process for each (url, handshake headers) key. A success is reused for the
# TTL; a failure for the floor, so an outage cannot turn construction rate into
# facilitator request rate.
SUPPORTED_TTL_S = 6 * 60 * 60.0
SUPPORTED_FAILURE_FLOOR_S = 30.0


class _SharedSupported:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.value: SupportedResponse | None = None
        self.error: Exception | None = None
        self.at = 0.0


_shared_supported: dict[str, _SharedSupported] = {}
_shared_supported_lock = threading.Lock()


def reset_shared_supported() -> None:
    """Forget every shared /supported result. For tests."""

    with _shared_supported_lock:
        _shared_supported.clear()


class FacilitatorClient(HTTPFacilitatorClient):
    """x402 facilitator client with Weft settlement classification."""

    def __init__(
        self,
        config: WeftFacilitatorConfig | str | None = None,
        share_key: str | None = None,
    ) -> None:
        if isinstance(config, str):
            config = {"url": config}
        super().__init__(config)
        self._share_key = share_key

    def get_supported(self) -> SupportedResponse:
        if self._share_key is None:
            return super().get_supported()
        with _shared_supported_lock:
            entry = _shared_supported.setdefault(self._share_key, _SharedSupported())
        with entry.lock:
            age = time.monotonic() - entry.at
            if entry.error is not None and age < SUPPORTED_FAILURE_FLOOR_S:
                raise entry.error
            if entry.value is not None and age < SUPPORTED_TTL_S:
                return entry.value
            try:
                value = super().get_supported()
            except Exception as error:
                entry.value, entry.error, entry.at = None, error, time.monotonic()
                raise
            entry.value, entry.error, entry.at = value, None, time.monotonic()
            return value

    async def settle(
        self,
        payload: PaymentPayload | PaymentPayloadV1,
        requirements: PaymentRequirements | PaymentRequirementsV1,
    ) -> SettleResponse:
        payload_dict = payload.model_dump(by_alias=True, exclude_none=True)
        method = SETTLEMENT_HTTP_METHOD.get()
        if method:
            payload_dict["httpMethod"] = method
        requirements_dict = requirements.model_dump(by_alias=True, exclude_none=True)
        hooks = self._get_async_client().event_hooks["response"]
        if _record_settle_status not in hooks:
            hooks.append(_record_settle_status)
        token = _settle_status.set(0)
        try:
            return await self._settle_http(
                payload.x402_version,
                payload_dict,
                requirements_dict,
            )
        except SettleError as error:
            if _settle_status.get() != 503 or (
                error.error_reason == "settlement_pending" and error.transaction
            ):
                raise
            raise FacilitatorUnavailableError() from error
        except ValueError as error:
            classified = _settle_failure(error)
            if classified is not None:
                raise classified from error
            raise
        except httpx.TransportError as error:
            raise FacilitatorUnavailableError() from error
        finally:
            _settle_status.reset(token)


def create_facilitator_client(
    config: WeftFacilitatorConfig | None = None,
    weft_auth_headers: Mapping[str, Mapping[str, str]] | None = None,
) -> FacilitatorClient:
    """Create a facilitator client. The API key is not logged."""

    url = resolve_url(config)
    validate_url(url)
    create_headers = _merged_create_headers(_seller_create_headers(config), weft_auth_headers)
    client_config: dict[str, Any] = {"url": url}
    if create_headers is not None:
        client_config["create_headers"] = create_headers
    share_key = None
    if weft_auth_headers is not None:
        supported = dict(weft_auth_headers.get("supported", {}))
        share_key = f"{url}\n{json.dumps(supported, sort_keys=True)}"
    return FacilitatorClient(client_config, share_key)
