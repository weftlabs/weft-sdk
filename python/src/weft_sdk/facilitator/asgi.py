"""Pure ASGI payment middleware for Starlette and FastAPI.

Importing this module does not import FastAPI. The wire challenge, verify, and
settle calls go through the upstream ``x402`` HTTP resource server.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import warnings
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from typing import Any, cast, overload
from urllib.parse import parse_qs

from x402.http import PaywallConfig, PaywallProvider, x402HTTPResourceServer
from x402.http.constants import SETTLEMENT_OVERRIDES_HEADER
from x402.http.types import HTTPProcessResult, HTTPRequestContext, HTTPTransportContext
from x402.schemas.hooks import VerifiedPaymentCancellationReason, VerifiedPaymentCancelOptions
from x402.server import x402ResourceServer

from .client import WeftFacilitatorConfig, create_facilitator_client
from .extensions import register_dynamic_extensions
from .handshake import ADAPTER_NAME, build_facilitator_auth_headers, note_middleware_construction
from .product import apply_product_identity
from .replay import ResumeVerifiedPayment, payment_resume_candidate, resume_payment_result
from .settlement import (
    SETTLEMENT_HTTP_METHOD,
    before_handler_flow,
    completed_before_settlement,
    is_facilitator_unavailable,
    is_facilitator_unavailable_response,
    is_json_response,
    payment_response_headers,
    settles_after_handler,
    with_private_cache_control,
)
from .warn import console_warn

FACILITATOR_SYNC_RETRY_FLOOR_S = 30.0
Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
# Starlette and other frameworks type ASGI messages as MutableMapping.
_MutableMessage = MutableMapping[str, Any]
MutableMappingASGIApp = Callable[
    [
        _MutableMessage,
        Callable[[], Awaitable[_MutableMessage]],
        Callable[[_MutableMessage], Awaitable[None]],
    ],
    Awaitable[None],
]


class _ASGIAdapter:
    """Framework-agnostic request view for one ASGI HTTP scope."""

    def __init__(self, scope: Scope, body: bytes) -> None:
        self._scope = scope
        self._body = body
        self._headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope.get("headers", [])
        }

    def get_header(self, name: str) -> str | None:
        return self._headers.get(name.lower())

    def get_method(self) -> str:
        method = self._scope.get("method", "GET")
        return str(method)

    def get_path(self) -> str:
        return str(self._scope.get("path", "/"))

    def get_url(self) -> str:
        scheme = self._scope.get("scheme", "http")
        host = self.get_header("host") or "localhost"
        return f"{scheme}://{host}{self.get_path()}"

    def get_accept_header(self) -> str:
        return self.get_header("accept") or ""

    def get_user_agent(self) -> str:
        return self.get_header("user-agent") or ""

    def get_query_params(self) -> dict[str, str | list[str]]:
        parsed = parse_qs(
            self._scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True
        )
        return {key: values if len(values) > 1 else values[0] for key, values in parsed.items()}

    def get_query_param(self, name: str) -> str | list[str] | None:
        return self.get_query_params().get(name)

    def get_body(self) -> Any:
        if not self._body:
            return None
        content_type = self.get_header("content-type") or ""
        if content_type.startswith("application/json"):
            try:
                return json.loads(self._body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._body
        return self._body


def _config_value(config: Mapping[str, Any] | None, *names: str, default: Any = None) -> Any:
    if not config:
        return default
    for name in names:
        if name in config and config[name] is not None:
            return config[name]
    return default


# Each keyword option and the config keys that give the same option today.
_OPTION_KEYS: dict[str, tuple[str, ...]] = {
    "api_key": ("api_key", "apiKey"),
    "facilitator": ("facilitator",),
    "schemes": ("schemes",),
    "paywall": ("paywall",),
    "paywall_config": ("paywall_config", "paywallConfig"),
    "sync_facilitator_on_start": ("sync_facilitator_on_start", "syncFacilitatorOnStart"),
    "resume_verified_payment": ("resume_verified_payment", "resumeVerifiedPayment"),
    "name": ("name",),
    "type": ("type",),
    "tags": ("tags",),
    "icon_url": ("icon_url", "iconUrl"),
    "product_id": ("product_id", "productId"),
    "manifest_hash": ("manifest_hash", "manifestHash"),
    "dimensions": ("dimensions",),
}


def _merge_options(config: Mapping[str, Any] | None, options: Mapping[str, Any]) -> dict[str, Any]:
    """Merge keyword options into the legacy config.

    Only ``None`` means "not given". A falsy keyword (``False``, ``[]``) is
    given. An option given both ways is a ``TypeError``.
    """

    merged = dict(config or {})
    for option, value in options.items():
        if value is None:
            continue
        for key in _OPTION_KEYS[option]:
            if merged.get(key) is not None:
                raise TypeError(f"{option} is given twice: as a keyword and as config[{key!r}]")
            merged.pop(key, None)
        merged[option] = value
    return merged


def _header_value(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for key, value in headers:
        if key.lower() == target:
            return value.decode("latin-1")
    return None


def _without_header(headers: list[tuple[bytes, bytes]], name: str) -> list[tuple[bytes, bytes]]:
    target = name.lower().encode("latin-1")
    return [(key, value) for key, value in headers if key.lower() != target]


def _upsert_header(
    headers: list[tuple[bytes, bytes]], name: str, value: str
) -> list[tuple[bytes, bytes]]:
    kept = _without_header(headers, name)
    kept.append((name.lower().encode("latin-1"), value.encode("latin-1")))
    return kept


async def _read_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        if message["type"] != "http.request":
            continue
        chunks.append(message.get("body", b"") or b"")
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay_receive(body: bytes) -> Receive:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


async def _send_response(
    send: Send, status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _encode_body(response: Any) -> tuple[list[tuple[bytes, bytes]], bytes]:
    headers = getattr(response, "headers", {}) or {}
    raw = [
        (str(name).encode("latin-1"), str(value).encode("latin-1"))
        for name, value in headers.items()
    ]
    body = getattr(response, "body", None)
    if is_json_response(response):
        payload = (
            b"{}"
            if body is None
            else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        return raw, payload
    if isinstance(body, bytes):
        return raw, body
    if isinstance(body, str):
        return raw, body.encode("utf-8")
    if body is None:
        return raw, b""
    return raw, str(body).encode("utf-8")


async def _send_with_settlement(
    send: Send,
    status: int,
    response_headers: list[tuple[bytes, bytes]],
    body: bytes,
    settlement_headers: Mapping[str, str],
) -> None:
    headers = list(response_headers)
    for name, value in settlement_headers.items():
        headers = _upsert_header(headers, name, value)
    existing = _header_value(headers, "cache-control")
    headers = _upsert_header(headers, "cache-control", with_private_cache_control(existing))
    headers = _without_header(headers, SETTLEMENT_OVERRIDES_HEADER)
    await _send_response(send, status, headers, body)


def _merge_headers(
    headers: list[tuple[bytes, bytes]],
    extra: Mapping[str, str] | None,
) -> list[tuple[bytes, bytes]]:
    if not isinstance(extra, Mapping) or not extra:
        return list(headers)
    merged = list(headers)
    for name, value in extra.items():
        merged = _upsert_header(merged, str(name), str(value))
    return merged


def _unavailable_response() -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    headers = [
        (b"retry-after", b"1"),
        (b"cache-control", with_private_cache_control(None).encode("latin-1")),
        (b"content-type", b"application/json; charset=UTF-8"),
    ]
    return 503, headers, b'{"error":"facilitator_unavailable"}'


class WeftASGIMiddleware:
    """ASGI middleware that requires x402 payment for the configured routes.

    ``routes`` uses the same shape as the TypeScript middleware: a path map or
    one route object. Options are keyword arguments, and the product fields
    (``name``, ``type``, ``tags``, ``icon_url``, ``product_id``,
    ``manifest_hash``, ``dimensions``) are applied to every protected route.
    The ``config`` Mapping still works but is deprecated.
    """

    def __init__(
        self,
        app: ASGIApp | MutableMappingASGIApp,
        routes: Mapping[str, Any] | None = None,
        config: Mapping[str, Any] | None = None,
        *,
        routes_config: Mapping[str, Any] | None = None,
        api_key: str | None = None,
        facilitator: WeftFacilitatorConfig | None = None,
        schemes: Sequence[Any] | None = None,
        paywall: PaywallProvider | None = None,
        paywall_config: PaywallConfig | None = None,
        sync_facilitator_on_start: bool | None = None,
        resume_verified_payment: ResumeVerifiedPayment | None = None,
        name: str | None = None,
        type: str | None = None,
        tags: list[str] | None = None,
        icon_url: str | None = None,
        product_id: str | None = None,
        manifest_hash: str | None = None,
        dimensions: list[str] | None = None,
    ) -> None:
        # ASGI servers pass dict messages, which both app shapes accept.
        self.app = cast(ASGIApp, app)
        route_map = routes if routes is not None else routes_config
        if route_map is None:
            raise TypeError("routes is required")
        if config is not None:
            warnings.warn(
                "the WeftASGIMiddleware config Mapping is deprecated; "
                "pass each option as a keyword argument",
                DeprecationWarning,
                stacklevel=2,
            )
        self._config = _merge_options(
            config,
            {
                "api_key": api_key,
                "facilitator": facilitator,
                "schemes": schemes,
                "paywall": paywall,
                "paywall_config": paywall_config,
                "sync_facilitator_on_start": sync_facilitator_on_start,
                "resume_verified_payment": resume_verified_payment,
                "name": name,
                "type": type,
                "tags": tags,
                "icon_url": icon_url,
                "product_id": product_id,
                "manifest_hash": manifest_hash,
                "dimensions": dimensions,
            },
        )
        facilitator = _config_value(self._config, "facilitator")
        facilitator_config: WeftFacilitatorConfig | None = (
            dict(facilitator) if isinstance(facilitator, Mapping) else None
        )
        note_middleware_construction()
        auth_headers = build_facilitator_auth_headers(
            ADAPTER_NAME,
            _config_value(self._config, "api_key", "apiKey"),
            self._config,
        )
        self._client = create_facilitator_client(facilitator_config, auth_headers)
        resource_server = x402ResourceServer(self._client)
        register_dynamic_extensions(resource_server, route_map)
        for registration in _config_value(self._config, "schemes", default=[]) or []:
            if isinstance(registration, Mapping):
                network = registration.get("network")
                scheme_server = registration.get("server")
            else:
                network = getattr(registration, "network", None)
                scheme_server = getattr(registration, "server", None)
            if network is None or scheme_server is None:
                raise TypeError("schemes entries need network and server")
            resource_server.register(network, scheme_server)
        applied = apply_product_identity(route_map, self._config)
        self._http = x402HTTPResourceServer(resource_server, cast(Any, applied))
        paywall = _config_value(self._config, "paywall")
        if paywall is not None:
            self._http.register_paywall_provider(paywall)
        self._paywall_config = _config_value(self._config, "paywall_config", "paywallConfig")
        self._resume = _config_value(
            self._config,
            "resume_verified_payment",
            "resumeVerifiedPayment",
        )
        self._sync_on_start = bool(
            _config_value(
                self._config,
                "sync_facilitator_on_start",
                "syncFacilitatorOnStart",
                default=True,
            )
        )
        self._synced = False
        self._in_flight = False
        self._last_failed = 0.0
        self._boot_done = threading.Event()
        self._lock = threading.Lock()
        self._warned_missing_before = False
        if self._sync_on_start:
            self._start_sync(boot=True)
        else:
            self._boot_done.set()

    # Two typed shapes, so the wrapper fits where a dict-typed ASGI app is
    # expected and where Starlette expects its MutableMapping-typed app
    # (``starlette.types.ASGIApp``, ``Mount``). At runtime both are dicts.
    @overload
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None: ...

    @overload
    async def __call__(
        self,
        scope: _MutableMessage,
        receive: Callable[[], Awaitable[_MutableMessage]],
        send: Callable[[_MutableMessage], Awaitable[None]],
    ) -> None: ...

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        preview = _ASGIAdapter(scope, b"")
        context = HTTPRequestContext(adapter=preview, path=path, method=method)
        if not self._http.requires_payment(context):
            await self.app(scope, receive, send)
            return
        await self._wait_for_boot()
        self._maybe_retry_sync()
        method_token = SETTLEMENT_HTTP_METHOD.set(method.upper())
        try:
            await self._handle_protected(scope, receive, send, method, path)
        finally:
            SETTLEMENT_HTTP_METHOD.reset(method_token)

    async def _handle_protected(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        method: str,
        path: str,
    ) -> None:
        body = await _read_body(receive)
        adapter = _ASGIAdapter(scope, body)
        payment_header = adapter.get_header("payment-signature") or adapter.get_header("x-payment")
        request_context = HTTPRequestContext(
            adapter=adapter,
            path=path,
            method=method,
            payment_header=payment_header,
        )
        try:
            result = await self._process(request_context)
        except Exception:
            raise
        if _result_type(result) == "no-payment-required":
            await self.app(scope, _replay_receive(body), send)
            return
        if _result_type(result) == "payment-error":
            response = _result_field(result, "response")
            if response is not None and is_facilitator_unavailable_response(response):
                status, headers, payload = _unavailable_response()
                await _send_response(send, status, headers, payload)
                return
            headers, payload = _encode_body(response)
            await _send_response(send, int(getattr(response, "status", 402)), headers, payload)
            return
        if _result_type(result) != "payment-verified":
            await self.app(scope, _replay_receive(body), send)
            return
        await self._run_paid(scope, body, send, request_context, result)

    async def _process(self, context: HTTPRequestContext) -> Any:
        candidate = payment_resume_candidate(context)
        resumed = None
        if candidate is not None and self._resume is not None:
            resumed = self._resume(context, candidate)
            if isinstance(resumed, Awaitable):
                resumed = await resumed
        if resumed:
            built = resume_payment_result(self._http._server, resumed, context)  # noqa: SLF001
            requirements = built["paymentRequirements"]
            verified = HTTPProcessResult(
                type="payment-verified",
                payment_payload=built["paymentPayload"],
                payment_requirements=requirements,
                declared_extensions=built.get("declaredExtensions"),
                cancellation_dispatcher=built.get("cancellationDispatcher"),
                before_handler_settlement=completed_before_settlement(
                    built.get("beforeHandlerSettlement"),
                    requirements,
                ),
            )
            return verified
        return await self._http.process_http_request(context, self._paywall_config)

    async def _run_paid(
        self,
        scope: Scope,
        body: bytes,
        send: Send,
        context: HTTPRequestContext,
        result: Any,
    ) -> None:
        payload = _result_field(result, "payment_payload", "paymentPayload")
        requirements = _result_field(result, "payment_requirements", "paymentRequirements")
        declared = _result_field(result, "declared_extensions", "declaredExtensions")
        dispatcher = _result_field(result, "cancellation_dispatcher", "cancellationDispatcher")
        status = 500
        response_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []
        complete = False

        async def capture(message: Message) -> None:
            nonlocal status, complete
            if message["type"] == "http.response.start":
                status = int(message["status"])
                response_headers[:] = list(message.get("headers") or [])
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b"") or b"")
                if not message.get("more_body", False):
                    complete = True

        before = _result_field(result, "before_handler_settlement", "beforeHandlerSettlement")
        try:
            await self.app(scope, _replay_receive(body), capture)
        except Exception as error:
            cancel_settlement = await _cancel(dispatcher, "handler_threw", error=error)
            failure_headers = self._http.create_failure_path_settlement_headers(
                cancel_settlement,
                before,
                payload,
            )
            if not isinstance(failure_headers, dict) or not failure_headers:
                raise
            await _send_response(
                send,
                500,
                _merge_headers([(b"content-type", b"application/json")], failure_headers),
                b'{"error":"Internal Server Error"}',
            )
            return
        if not complete or status >= 400:
            cancel_settlement = await _cancel(
                dispatcher,
                "handler_failed",
                response_status=status if complete else 500,
            )
            failure_headers = self._http.create_failure_path_settlement_headers(
                cancel_settlement,
                before,
                payload,
                _header_value(response_headers, "cache-control"),
            )
            if complete:
                await _send_response(
                    send,
                    status,
                    _merge_headers(response_headers, failure_headers),
                    b"".join(chunks),
                )
            else:
                await _send_response(
                    send,
                    500,
                    _merge_headers([(b"content-type", b"application/json")], failure_headers),
                    b"{}",
                )
            return
        header_record = {
            key.decode("latin-1"): value.decode("latin-1") for key, value in response_headers
        }
        overrides = None
        raw_overrides = _header_value(response_headers, SETTLEMENT_OVERRIDES_HEADER)
        if raw_overrides:
            try:
                parsed = json.loads(raw_overrides)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                overrides = parsed
        flow = before_handler_flow(before)
        if flow is not None and not settles_after_handler(flow):
            echoed: dict[str, str] = {}
            if isinstance(before, Mapping):
                echoed = payment_response_headers(before.get("result"))
            elif before is not None:
                echoed = payment_response_headers(getattr(before, "result", None))
            if not echoed and not self._warned_missing_before:
                self._warned_missing_before = True
                console_warn(
                    "[weft] payment flow settles before the handler, but no "
                    "before-handler settlement was restored; skipping after-handler settle"
                )
            await _send_with_settlement(
                send,
                status,
                response_headers,
                b"".join(chunks),
                echoed,
            )
            return
        settle_result = await self._http.process_settlement(
            payload,
            requirements,
            context=context,
            settlement_overrides=overrides,
            declared_extensions=declared,
            transport_context=HTTPTransportContext(
                request=context,
                response_body=b"".join(chunks),
                response_headers=header_record,
            ),
        )
        if not getattr(settle_result, "success", False):
            if is_facilitator_unavailable(getattr(settle_result, "error_reason", None)):
                status_code, headers, payload_bytes = _unavailable_response()
                await _send_response(send, status_code, headers, payload_bytes)
                return
            failure = getattr(settle_result, "response", None)
            if failure is not None and is_facilitator_unavailable_response(failure):
                status_code, headers, payload_bytes = _unavailable_response()
                await _send_response(send, status_code, headers, payload_bytes)
                return
            if failure is not None:
                headers, payload_bytes = _encode_body(failure)
                await _send_response(
                    send, int(getattr(failure, "status", 402)), headers, payload_bytes
                )
                return
            await _send_response(
                send,
                402,
                [(b"content-type", b"application/json")],
                b"{}",
            )
            return
        settle_headers = getattr(settle_result, "headers", None) or {}
        await _send_with_settlement(
            send,
            status,
            response_headers,
            b"".join(chunks),
            {str(name): str(value) for name, value in settle_headers.items()},
        )

    async def _wait_for_boot(self) -> None:
        if self._boot_done.is_set():
            return
        await asyncio.to_thread(self._boot_done.wait)

    def _maybe_retry_sync(self) -> None:
        if not self._sync_on_start or self._synced:
            return
        if time.monotonic() - self._last_failed < FACILITATOR_SYNC_RETRY_FLOOR_S:
            return
        self._start_sync(boot=False)

    def _start_sync(self, *, boot: bool) -> None:
        with self._lock:
            if self._in_flight:
                return
            self._in_flight = True

        def run() -> None:
            try:
                self._http.initialize()
                self._synced = True
            except Exception as error:  # noqa: BLE001 - boot must not kill the process
                self._last_failed = time.monotonic()
                console_warn(
                    "[weft] facilitator sync failed; payment-protected routes "
                    "degrade until a later attempt succeeds: "
                    f"{error}"
                )
            finally:
                self._in_flight = False
                if boot:
                    self._boot_done.set()

        threading.Thread(target=run, name="weft-facilitator-sync", daemon=True).start()


def weft_payment_middleware(
    app: ASGIApp | MutableMappingASGIApp,
    routes: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    routes_config: Mapping[str, Any] | None = None,
    api_key: str | None = None,
    facilitator: WeftFacilitatorConfig | None = None,
    schemes: Sequence[Any] | None = None,
    paywall: PaywallProvider | None = None,
    paywall_config: PaywallConfig | None = None,
    sync_facilitator_on_start: bool | None = None,
    resume_verified_payment: ResumeVerifiedPayment | None = None,
    name: str | None = None,
    type: str | None = None,
    tags: list[str] | None = None,
    icon_url: str | None = None,
    product_id: str | None = None,
    manifest_hash: str | None = None,
    dimensions: list[str] | None = None,
) -> WeftASGIMiddleware:
    """Wrap an ASGI app with Weft payment protection.

    Takes the same keyword options as :class:`WeftASGIMiddleware`.
    """

    return WeftASGIMiddleware(
        app,
        routes,
        config,
        routes_config=routes_config,
        api_key=api_key,
        facilitator=facilitator,
        schemes=schemes,
        paywall=paywall,
        paywall_config=paywall_config,
        sync_facilitator_on_start=sync_facilitator_on_start,
        resume_verified_payment=resume_verified_payment,
        name=name,
        type=type,
        tags=tags,
        icon_url=icon_url,
        product_id=product_id,
        manifest_hash=manifest_hash,
        dimensions=dimensions,
    )


def _result_type(result: Any) -> str | None:
    if isinstance(result, HTTPProcessResult):
        return result.type
    if isinstance(result, Mapping):
        value = result.get("type")
        return str(value) if value is not None else None
    value = getattr(result, "type", None)
    return str(value) if value is not None else None


def _result_field(result: Any, *names: str) -> Any:
    if isinstance(result, Mapping):
        for name in names:
            if name in result:
                return result[name]
        return None
    for name in names:
        if hasattr(result, name):
            value = getattr(result, name)
            if value is not None or name == names[-1]:
                return value
    return None


async def _cancel(
    dispatcher: Any,
    reason: VerifiedPaymentCancellationReason,
    error: BaseException | None = None,
    response_status: int | None = None,
) -> Any:
    if dispatcher is None:
        return None
    options = VerifiedPaymentCancelOptions(
        reason=reason,
        error=error,
        response_status=response_status,
    )
    cancel = getattr(dispatcher, "cancel", None)
    if cancel is None:
        return None
    result = cancel(options)
    if isinstance(result, Awaitable):
        return await result
    return result
