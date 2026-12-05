package facilitator_test

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"

	"github.com/weftlabs/weft-sdk/go/facilitator"
)

// parseUSDC turns a dollar price such as "$0.01" into USDC base units on
// Base Sepolia, exactly. It rejects negative, zero and sub-unit prices. A
// seller supplies the ParsePrice for each scheme.
func parseUSDC(price string) (string, string, map[string]any, error) {
	whole, fraction, _ := strings.Cut(strings.TrimPrefix(price, "$"), ".")
	digits := whole + fraction + strings.Repeat("0", max(0, 6-len(fraction)))
	units, err := strconv.ParseUint(digits, 10, 64)
	if whole == "" || len(fraction) > 6 || strings.Trim(whole+fraction, "0123456789") != "" || err != nil || units == 0 {
		return "", "", nil, fmt.Errorf("price %q is not a positive USDC amount with at most 6 decimals", price)
	}
	return strconv.FormatUint(units, 10), "0x036CbD53842c5426634e7929541eC2318f3dCF7e", nil, nil
}

// The README seller example. The premium route comes first: the first
// declared match wins, so a wildcard first would charge $0.01 for it.
func ExamplePaymentMiddleware() {
	weft := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"kinds":[{"x402Version":2,"scheme":"exact","network":"eip155:84532"}]}`))
	}))
	defer weft.Close()

	middleware, err := facilitator.PaymentMiddleware([]facilitator.Route{
		{Pattern: "/api/premium", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
			Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$1.00",
		}}},
		{Pattern: "/api/*", Config: facilitator.RouteConfig{Accepts: facilitator.PaymentOption{
			Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "$0.01",
		}}},
	}, facilitator.MiddlewareConfig{
		Facilitator: &facilitator.Config{URL: weft.URL}, // https://x402.weft.network in production
		Schemes:     []facilitator.Scheme{{Name: "exact", Network: "eip155:84532", ParsePrice: parseUSDC}},
	})
	if err != nil {
		panic(err)
	}
	handler := middleware(http.NotFoundHandler())

	for _, path := range []string{"/api/premium", "/api/search"} {
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, path, nil))
		var challenge struct{ Accepts []struct{ Amount string } }
		decoded, _ := base64.StdEncoding.DecodeString(recorder.Header().Get("PAYMENT-REQUIRED"))
		_ = json.Unmarshal(decoded, &challenge)
		fmt.Println(path, recorder.Code, challenge.Accepts[0].Amount)
	}
	// Output:
	// /api/premium 402 1000000
	// /api/search 402 10000
}
