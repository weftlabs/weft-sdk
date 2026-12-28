"""Typed reads of Core's HTTPProcessResult, through a raw ASGI app.

Core's process step is replaced with a stub, so each test controls the
result the middleware sees. No facilitator socket is needed.
"""

from __future__ import annotations

from typing import Any

import pytest
from x402.http import encode_payment_signature_header
from x402.http.types import HTTPProcessResult
from x402.schemas import PaymentPayload, PaymentRequirements

from weft_sdk.facilitator.asgi import WeftASGIMiddleware

NETWORK = "eip155:84532"
REQUIREMENTS = PaymentRequirements(
    scheme="exact",
    network=NETWORK,
    asset="0x036CbD53842c5426634e7929541eC2318f3dCF7e",
    amount="10000",
    payTo="0x0000000000000000000000000000000000000001",
    maxTimeoutSeconds=60,
)
PAYLOAD = PaymentPayload(payload={"signature": "test"}, accepted=REQUIREMENTS)


class SettleSuccess:
    success = True
    headers = {"payment-response": "settled"}


def _middleware(
    handler_status: int,
    calls: list[str],
    *,
    result: HTTPProcessResult | None = None,
    resume: Any = None,
) -> WeftASGIMiddleware:
    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        calls.append("handler")
        await send({"type": "http.response.start", "status": handler_status, "headers": []})
        await send({"type": "http.response.body", "body": b"handled"})

    middleware = WeftASGIMiddleware(
        app,
        {"GET /paid": {"accepts": {"scheme": "exact", "network": NETWORK, "payTo": "0x1"}}},
        {"syncFacilitatorOnStart": False, "resumeVerifiedPayment": resume},
    )
    http: Any = middleware._http  # noqa: SLF001
    http.requires_payment = lambda _context: True

    async def process(_context: Any, _paywall: Any = None) -> HTTPProcessResult:
        assert result is not None, "the resume path must not reach Core"
        calls.append("core")
        return result

    async def settle(*_args: Any, **_kwargs: Any) -> SettleSuccess:
        calls.append("settle")
        return SettleSuccess()

    http.process_http_request = process
    http.process_settlement = settle
    return middleware


async def _call(
    middleware: WeftASGIMiddleware,
    headers: list[tuple[bytes, bytes]] | None = None,
    sent: list[dict[str, Any]] | None = None,
) -> tuple[int, bytes]:
    if sent is None:
        sent = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/paid", "headers": headers or []}
    await middleware(scope, receive, send)
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def _paid_headers() -> list[tuple[bytes, bytes]]:
    return [(b"payment-signature", encode_payment_signature_header(PAYLOAD).encode())]


@pytest.mark.asyncio
async def test_payment_error_without_response_is_an_empty_402() -> None:
    calls: list[str] = []
    middleware = _middleware(200, calls, result=HTTPProcessResult(type="payment-error"))
    sent: list[dict[str, Any]] = []
    assert await _call(middleware, sent=sent) == (402, b"")
    assert sent[0]["headers"] == []
    assert calls == ["core"]


@pytest.mark.asyncio
async def test_cold_verified_result_runs_the_handler_and_settles() -> None:
    calls: list[str] = []
    result = HTTPProcessResult(
        type="payment-verified", payment_payload=PAYLOAD, payment_requirements=REQUIREMENTS
    )
    middleware = _middleware(200, calls, result=result)
    assert await _call(middleware) == (200, b"handled")
    assert calls == ["core", "handler", "settle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["payment_payload", "payment_requirements"])
async def test_verified_result_without_payload_stops_before_the_handler(missing: str) -> None:
    calls: list[str] = []
    fields: dict[str, Any] = {
        "payment_payload": PAYLOAD,
        "payment_requirements": REQUIREMENTS,
        missing: None,
    }
    result = HTTPProcessResult(type="payment-verified", **fields)
    middleware = _middleware(200, calls, result=result)
    with pytest.raises(RuntimeError, match="no payment payload or requirements"):
        await _call(middleware)
    assert calls == ["core"]


@pytest.mark.asyncio
async def test_resumed_result_without_dispatcher_uses_core_dispatcher() -> None:
    calls: list[str] = []

    def resume(_context: Any, candidate: dict[str, Any]) -> dict[str, Any]:
        return {
            "paymentPayload": candidate["paymentPayload"],
            "paymentRequirements": candidate["paymentRequirements"],
        }

    middleware = _middleware(200, calls, resume=resume)
    assert await _call(middleware, _paid_headers()) == (200, b"handled")
    assert calls == ["handler", "settle"]


class SyncDispatcher:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    def cancel(self, options: Any) -> None:
        self.reasons.append(options.reason)


class AsyncDispatcher(SyncDispatcher):
    async def cancel(self, options: Any) -> None:  # type: ignore[override]
        self.reasons.append(options.reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatcher_class", [SyncDispatcher, AsyncDispatcher])
async def test_resumed_result_with_custom_dispatcher_is_cancelled(
    dispatcher_class: type[SyncDispatcher],
) -> None:
    calls: list[str] = []
    dispatcher = dispatcher_class()

    def resume(_context: Any, candidate: dict[str, Any]) -> dict[str, Any]:
        return {
            "paymentPayload": candidate["paymentPayload"],
            "paymentRequirements": candidate["paymentRequirements"],
            "cancellationDispatcher": dispatcher,
        }

    middleware = _middleware(500, calls, resume=resume)
    assert await _call(middleware, _paid_headers()) == (500, b"handled")
    assert calls == ["handler"]
    assert dispatcher.reasons == ["handler_failed"]
