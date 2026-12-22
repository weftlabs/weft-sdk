"""Keyword options for WeftASGIMiddleware and weft_payment_middleware.

The legacy ``config`` Mapping keeps working (with a DeprecationWarning).
The keyword path is checked against a real facilitator socket, through a
raw ASGI app and through Starlette's ``add_middleware``.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from typing import Any

import pytest
from starlette.applications import Starlette
from test_facilitator_asgi import (
    API_KEY,
    NETWORK,
    PAY_TO,
    ExactScheme,
    FacilitatorState,
    _app,
    _calls,
    _facilitator,
    _http,
)
from x402.http import decode_payment_required_header

from weft_sdk.facilitator import weft_payment_middleware
from weft_sdk.facilitator.asgi import WeftASGIMiddleware

ROUTES = {
    "GET /v1/search": {
        "accepts": {"scheme": "exact", "network": NETWORK, "payTo": PAY_TO, "price": "$0.01"},
    }
}


def _keywords(url: str) -> dict[str, Any]:
    return {
        "api_key": API_KEY,
        "facilitator": {"url": url},
        "schemes": [{"network": NETWORK, "server": ExactScheme()}],
        "name": "Acme Pricing API",
        "type": "api",
        "tags": ["pricing"],
        "icon_url": "https://acme.test/icon.png",
        "product_id": "prod_1",
        "manifest_hash": "sha256:abc",
    }


def _legacy_config(url: str) -> dict[str, Any]:
    return {
        "apiKey": API_KEY,
        "facilitator": {"url": url},
        "schemes": [{"network": NETWORK, "server": ExactScheme()}],
        "name": "Acme Pricing API",
        "type": "api",
        "tags": ["pricing"],
        "iconUrl": "https://acme.test/icon.png",
        "productId": "prod_1",
        "manifestHash": "sha256:abc",
    }


def _starlette(url: str) -> Any:
    app = Starlette()
    app.add_middleware(WeftASGIMiddleware, routes=ROUTES, **_keywords(url))
    return app


BUILDERS: dict[str, Callable[[str], Any]] = {
    "legacy config": lambda url: WeftASGIMiddleware(_app(200, []), ROUTES, _legacy_config(url)),
    "class keywords": lambda url: WeftASGIMiddleware(_app(200, []), ROUTES, **_keywords(url)),
    "factory routes_config": lambda url: weft_payment_middleware(
        _app(200, []), routes_config=ROUTES, **_keywords(url)
    ),
    "factory keywords": lambda url: weft_payment_middleware(
        _app(200, []), ROUTES, **_keywords(url)
    ),
    "starlette add_middleware": _starlette,
}


async def _challenge(build: Callable[[str], Any]) -> tuple[dict[str, Any], str | None]:
    state = FacilitatorState()
    server, url = _facilitator(state)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            app = build(url)
        status, headers, _ = await _http(app, "GET", "/v1/search")
        assert status == 402
        supported = _calls(state, "/supported")
        auth = supported[0]["headers"].get("Authorization") if supported else None
        challenge = decode_payment_required_header(headers["payment-required"])
        dumped = challenge.model_dump(by_alias=True)
        del dumped["resource"]["url"]  # each facilitator listens on its own port
        return dumped, auth
    finally:
        server.shutdown()
        server.server_close()


async def test_every_call_form_builds_the_same_challenge() -> None:
    results = {form: await _challenge(build) for form, build in BUILDERS.items()}
    expected = results["legacy config"]
    assert expected[0]["resource"]["serviceName"] == "Acme Pricing API"
    assert expected[1] == f"Bearer {API_KEY}"
    for form, result in results.items():
        assert result == expected, form


def test_misspelled_keyword_is_a_type_error() -> None:
    with pytest.raises(TypeError):
        WeftASGIMiddleware(_app(200, []), ROUTES, apikey=API_KEY)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("keyword", "config_key", "value"),
    [
        ("api_key", "apiKey", API_KEY),
        ("icon_url", "iconUrl", "https://acme.test/icon.png"),
        ("tags", "tags", []),
        ("sync_facilitator_on_start", "syncFacilitatorOnStart", False),
    ],
)
def test_an_option_given_twice_is_a_type_error(keyword: str, config_key: str, value: Any) -> None:
    config = {"syncFacilitatorOnStart": False, config_key: value}
    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(TypeError, match=rf"{keyword}.*{config_key}"),
    ):
        WeftASGIMiddleware(_app(200, []), ROUTES, config, **{keyword: value})


def test_a_config_key_set_to_none_is_not_given() -> None:
    with pytest.warns(DeprecationWarning):
        middleware = WeftASGIMiddleware(
            _app(200, []),
            ROUTES,
            {"iconUrl": None, "syncFacilitatorOnStart": False},
            icon_url="https://acme.test/icon.png",
        )
    assert middleware._config["icon_url"] == "https://acme.test/icon.png"  # noqa: SLF001
    assert "iconUrl" not in middleware._config  # noqa: SLF001


def test_falsy_keywords_are_kept() -> None:
    state = FacilitatorState()
    server, url = _facilitator(state)
    try:
        middleware = WeftASGIMiddleware(
            _app(200, []),
            ROUTES,
            facilitator={"url": url},
            sync_facilitator_on_start=False,
            tags=[],
        )
        assert middleware._sync_on_start is False  # noqa: SLF001
        assert middleware._config["tags"] == []  # noqa: SLF001
        assert _calls(state, "/supported") == []
    finally:
        server.shutdown()
        server.server_close()


def test_only_the_config_mapping_is_deprecated() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        WeftASGIMiddleware(_app(200, []), ROUTES, sync_facilitator_on_start=False)
        WeftASGIMiddleware(_app(200, []), routes_config=ROUTES, sync_facilitator_on_start=False)
        weft_payment_middleware(
            _app(200, []), routes_config=ROUTES, sync_facilitator_on_start=False
        )
        weft_payment_middleware(_app(200, []), ROUTES, sync_facilitator_on_start=False)
    with pytest.warns(DeprecationWarning, match="config Mapping is deprecated"):
        WeftASGIMiddleware(_app(200, []), ROUTES, {"syncFacilitatorOnStart": False})
    with pytest.warns(DeprecationWarning, match="config Mapping is deprecated"):
        weft_payment_middleware(_app(200, []), ROUTES, {"syncFacilitatorOnStart": False})
