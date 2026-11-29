# weft-sdk (Go)

Unified Weft SDK for the Weft API and x402 Facilitator.

## Install

```bash
go get github.com/weftlabs/weft-sdk/go
```

## Seller middleware

Routes are a slice. The first declared match wins. A duplicate pattern is an error.

```go
middleware, err := facilitator.PaymentMiddleware([]facilitator.Route{
    {Pattern: "/api/*", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
        Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$0.01",
    }}},
    {Pattern: "/api/premium", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
        Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$1.00",
    }}},
}, facilitator.MiddlewareConfig{
    Facilitator: &facilitator.Config{URL: "https://x402.weft.network"},
})
```

`Accepts` also takes `[]facilitator.PaymentOption`, and the raw forms
`map[string]any` and `[]any` of maps, with the keys `scheme`, `network`,
`payTo`, `price`, `maxTimeoutSeconds` and `extra`. A typed option is copied
when the middleware is built (its `Extra` map is shared, not copied). A raw map
is read again on each request.
