# weft-sdk (Go)

Unified Weft SDK for the Weft API and x402 Facilitator.

## Install

```bash
go get github.com/weftlabs/weft-sdk/go
```

## Seller middleware

Routes are a slice. The first declared match wins. A duplicate pattern is an error.

```go
// parseUSDC turns "$0.01" into USDC base units (USDC on Base Sepolia), exactly.
// It rejects negative, zero and sub-unit prices. Each scheme needs a ParsePrice.
func parseUSDC(price string) (string, string, map[string]any, error) {
    whole, fraction, _ := strings.Cut(strings.TrimPrefix(price, "$"), ".")
    digits := whole + fraction + strings.Repeat("0", max(0, 6-len(fraction)))
    units, err := strconv.ParseUint(digits, 10, 64)
    if whole == "" || len(fraction) > 6 || strings.Trim(whole+fraction, "0123456789") != "" || err != nil || units == 0 {
        return "", "", nil, fmt.Errorf("price %q is not a positive USDC amount with at most 6 decimals", price)
    }
    return strconv.FormatUint(units, 10), "0x036CbD53842c5426634e7929541eC2318f3dCF7e", nil, nil
}

middleware, err := facilitator.PaymentMiddleware([]facilitator.Route{
    // The first declared match wins, so the specific route comes first.
    {Pattern: "/api/premium", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
        Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$1.00",
    }}},
    {Pattern: "/api/*", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
        Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$0.01",
    }}},
}, facilitator.MiddlewareConfig{
    Facilitator: &facilitator.Config{URL: "https://x402.weft.network"},
    Schemes:     []facilitator.Scheme{{Name: "exact", Network: "eip155:84532", ParsePrice: parseUSDC}},
})
```

`facilitator/example_test.go` runs this example and checks both 402 challenges.

`Accepts` also takes `[]facilitator.PaymentOption`, and the raw forms
`map[string]any` and `[]any` of maps, with the keys `scheme`, `network`,
`payTo`, `price`, `maxTimeoutSeconds` and `extra`. A typed option is copied
when the middleware is built (its `Extra` map is shared, not copied). A raw map
is read again on each request.
