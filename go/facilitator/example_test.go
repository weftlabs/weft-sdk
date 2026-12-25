package facilitator_test

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"

	"github.com/weftlabs/weft-sdk/go/facilitator"
)

func ExamplePaymentMiddleware() {
	const network = "eip155:84532"
	// Offline fixture with a six-decimal asset and two fixed prices.
	scheme := facilitator.Scheme{
		Name: "exact", Network: network,
		ParsePrice: func(price string) (string, string, map[string]any, error) {
			amount, ok := map[string]string{"$1.00": "1000000", "$0.01": "10000"}[price]
			if !ok {
				return "", "", nil, fmt.Errorf("unknown price %q", price)
			}
			return amount, "fixture-asset", nil, nil
		},
	}
	route := func(pattern, price string) facilitator.Route {
		return facilitator.Route{Pattern: pattern, Config: facilitator.RouteConfig{
			Accepts: map[string]any{
				"scheme": scheme.Name, "network": network,
				"payTo": "fixture-wallet", "price": price,
			},
		}}
	}

	syncOnStart := false // Skip the facilitator handshake for this offline example.
	middleware, err := facilitator.PaymentMiddleware([]facilitator.Route{
		route("/api/premium", "$1.00"),
		route("/api/*", "$0.01"),
	}, facilitator.MiddlewareConfig{
		Schemes:     []facilitator.Scheme{scheme},
		SyncOnStart: &syncOnStart,
		Facilitator: &facilitator.Config{URL: "https://facilitator.example"},
	})
	if err != nil {
		panic(err)
	}

	handler := middleware(http.NotFoundHandler())
	for _, path := range []string{"/api/premium", "/api/basic"} {
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, httptest.NewRequest(http.MethodGet, path, nil))
		data, err := base64.StdEncoding.DecodeString(response.Header().Get("Payment-Required"))
		if err != nil {
			panic(err)
		}
		var challenge struct{ Accepts []struct{ Amount string } }
		if err := json.Unmarshal(data, &challenge); err != nil {
			panic(err)
		}
		fmt.Println(path, response.Code, challenge.Accepts[0].Amount)
	}
	// Output:
	// /api/premium 402 1000000
	// /api/basic 402 10000
}
