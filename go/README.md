# weft-sdk (Go)

Unified Weft SDK for the Weft API and x402 Facilitator.

## Install

```bash
go get github.com/weftlabs/weft-sdk/go
```

## Seller middleware

Import `github.com/weftlabs/weft-sdk/go/facilitator`. The first matching route
wins, so put `/api/premium` ($1.00) before `/api/*` ($0.01). Reversing the
order charges the lower price for both. Duplicate patterns are an error.

Run the [offline example](facilitator/example_test.go) from the `go/` directory
of a source checkout with `go test ./facilitator -run '^ExamplePaymentMiddleware$' -v`.
It checks both HTTP 402 challenges using an in-memory handler and a fixture
asset with six decimal places. It sends no payment.

For a real integration, set `MiddlewareConfig.APIKey` to your
[seller key](https://weft.network/dashboard/seller/api_keys), use your receiving
wallet for `payTo`, and leave `SyncOnStart` at its default. Register a matching
scheme in `MiddlewareConfig.Schemes` for each scheme and network you accept.
Its `ParsePrice` function must return the amount in atomic units, the asset
identifier and any required metadata. Without a matching parser, a protected
request returns HTTP 500 before the middleware can issue a challenge.
