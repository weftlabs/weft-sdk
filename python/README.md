# `weft-sdk` for Python

The supported Python buyer client for Weft. Generated OpenAPI APIs remain
available under `weft_sdk.generated` as an advanced escape hatch.

## Install and authenticate

Use Python compatible with the `requires-python` contract in
[pyproject.toml](pyproject.toml). For source development, use the pinned Mise
runtime and installation/build/unit steps in the
[repository README](../README.md#local-development-tools); those checks need
no buyer key. This package is a library, not a server, so no independent
start/stop step applies.

The examples below call a real Weft account and are optional consumer usage,
not source setup verification. Create a buyer `wk_*` key in
[Dashboard → API keys](https://weft.network/dashboard/buyer/api_keys), then:

```sh
pip install weft-sdk
export WEFT_API_KEY="wk_..."
```

## Search

```python
import os

from weft_sdk import Client

api_key = os.environ["WEFT_API_KEY"]
with Client(api_key=api_key) as weft:
    account = weft.me()
    results = weft.search(query="weather data API", max_results=5)

print(account.data)
print(results.results)
```

The client defaults to `https://weft.network`.

## Bounded paid fetch

Paid fetches require both a maximum cost and an idempotency key. Reuse the key
when retrying the same logical purchase after an uncertain response.

```python
from uuid import uuid4

idempotency_key = str(uuid4())
artifact = weft.fetch(
    url="https://merchant.example/data",
    max_cost_usd="0.05",
    idempotency_key=idempotency_key,
)
```

## Handle API errors

All buyer-client methods raise the same `WeftError` shape, including the HTTP
status, stable error code, request ID, retry hint, and structured details.

```python
from weft_sdk import WeftError

try:
    results = weft.search(query="weather data API")
except WeftError as error:
    print(error.status, error.code, error.request_id, error.retryable, error.charge)
    print(error.details)
    raise
```

- `401`: confirm that `WEFT_API_KEY` contains a current buyer `wk_*` key.
- `403`: inspect `code` and `details` for an insufficient balance or spending
  policy denial before changing the request.
- `409` (`IDEMPOTENCY_CONFLICT`): this buyer already used the supplied
  idempotency key for a different fetch request. Generate a new key for the
  new operation; the original operation retries unchanged with its own key.
  `retryable` is `False` — resending the conflicting request will conflict
  again.
- `429`: honor `Retry-After` and back off.
- `5xx`: retry transient failures with backoff; reuse the idempotency key for a
  paid fetch.
- `status == 0` (`NETWORK_ERROR`): the request failed before any Weft
  response, so the outcome is uncertain. `retryable` is `True`; retry with
  backoff and reuse the idempotency key for a paid fetch.
- `charge`: `"none"` means this call cannot have paid. For a fetch, Weft
  refused before it signed a payment (for example `EXCEEDED_MAX_COST` or
  `MERCHANT_RETURNED_NON_402`). `"possible"` means this fetch can have paid
  (a 5xx, a network error, `PAID_DELIVERY_FAILED`). After `"possible"`, retry
  only with the same idempotency key and the same request: Weft returns the
  stored response or reuses the existing payment. A new key can pay again.
  `"none"` covers this call only; an earlier call with the same key can still
  have paid.

See the [API reference](https://weft.network/docs) for the complete contract.
Product guides live on [weftlabs.com](https://weftlabs.com).

## Seller middleware

Use `WeftASGIMiddleware`. `weft_require_payment`, `weft_flask_require_payment`, and `WeftPaymentMiddleware` do not work on x402 2.x.
`create_auth_headers` must be synchronous. x402 reads those headers on a sync call.

Pass options as keyword arguments. Starlette and FastAPI give them to the
class through `add_middleware`. Each network needs a scheme server; the EVM
`exact` scheme comes with `pip install "x402[evm]"`:

```python
from starlette.applications import Starlette
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from weft_sdk.facilitator import WeftASGIMiddleware

NETWORK = "eip155:84532"  # Base Sepolia

app = Starlette()
app.add_middleware(
    WeftASGIMiddleware,
    routes={
        "GET /v1/search": {
            "accepts": {"scheme": "exact", "network": NETWORK, "payTo": "0x...", "price": "$0.01"},
        }
    },
    schemes=[{"network": NETWORK, "server": ExactEvmServerScheme()}],
    api_key="wk_live_...",
    name="Acme Pricing API",
    type="api",
)
```

`weft_payment_middleware(app, routes, ...)` takes the same keywords, including
`routes_config=`. The
`config` Mapping (`WeftASGIMiddleware(app, routes, {"apiKey": ...})`) still
works but is deprecated and gives a `DeprecationWarning`. An option given both
as a keyword and in `config` is a `TypeError`.
