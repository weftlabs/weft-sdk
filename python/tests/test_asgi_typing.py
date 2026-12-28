"""Seller code that wraps an ASGI app must type-check, in both app shapes.

Runs strict mypy on two consumer files against the installed package: a raw
ASGI handler typed with dicts (valid before keyword options), and a Starlette
app (typed with MutableMapping). Also checks that the public aliases still
construct dicts at runtime.
"""

from __future__ import annotations

from pathlib import Path

from mypy import api

from weft_sdk.facilitator.asgi import Message, Scope

LEGACY_DICT_HANDLER = """
from collections.abc import Awaitable, Callable
from typing import Any

from weft_sdk.facilitator import WeftASGIMiddleware, weft_payment_middleware


async def app(
    scope: dict[str, Any],
    receive: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    del scope, receive, send


direct = WeftASGIMiddleware(app, {"GET /x": {}}, sync_facilitator_on_start=False)
factory = weft_payment_middleware(app, routes_config={"GET /x": {}}, api_key="k")

# The wrapper itself is a dict-typed ASGI app.
Message = dict[str, Any]
wrapped: Callable[
    [Message, Callable[[], Awaitable[Message]], Callable[[Message], Awaitable[None]]],
    Awaitable[None],
] = direct
"""

STARLETTE_APP = """
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import ASGIApp

from weft_sdk.facilitator import WeftASGIMiddleware, weft_payment_middleware

app = Starlette()
app.add_middleware(WeftASGIMiddleware, routes={"GET /x": {}}, api_key="k")
direct = WeftASGIMiddleware(app, routes_config={"GET /x": {}}, name="Acme", tags=["a"])
factory = weft_payment_middleware(app, {"GET /x": {}}, product_id="p")

# The wrapper itself is a Starlette ASGI app.
wrapped: ASGIApp = weft_payment_middleware(app, routes={"GET /x": {}})
mount = Mount("/seller", app=WeftASGIMiddleware(app, routes={"GET /x": {}}))
"""

MISSPELLED = """
from starlette.applications import Starlette

from weft_sdk.facilitator import WeftASGIMiddleware

WeftASGIMiddleware(Starlette(), {"GET /x": {}}, apikey="k")
"""


def _mypy(tmp_path: Path, source: str) -> tuple[str, int]:
    consumer = tmp_path / "consumer.py"
    consumer.write_text(source)
    stdout, _, status = api.run(
        ["--strict", "--no-incremental", "--cache-dir", str(tmp_path / ".mypy"), str(consumer)]
    )
    return stdout, status


def test_a_dict_typed_asgi_handler_type_checks(tmp_path: Path) -> None:
    stdout, status = _mypy(tmp_path, LEGACY_DICT_HANDLER)
    assert status == 0, stdout


def test_a_starlette_app_type_checks(tmp_path: Path) -> None:
    stdout, status = _mypy(tmp_path, STARLETTE_APP)
    assert status == 0, stdout


def test_a_misspelled_keyword_is_a_type_error(tmp_path: Path) -> None:
    stdout, status = _mypy(tmp_path, MISSPELLED)
    assert status == 1
    assert 'Unexpected keyword argument "apikey"' in stdout


def test_the_public_aliases_still_build_dicts() -> None:
    assert Scope(type="http") == {"type": "http"}
    assert Message(type="http.request") == {"type": "http.request"}
