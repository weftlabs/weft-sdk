package facilitator

import (
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

// acceptsChallenge builds the middleware with sync off, sends one unpaid
// request, and returns the status and the decoded PAYMENT-REQUIRED header.
// The body is not compared: the 402 body is always {}.
func acceptsChallenge(t *testing.T, handler http.Handler) (int, map[string]any) {
	t.Helper()
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/paid", nil))
	return recorder.Code, decodeRequired(t, recorder.Header().Get(paymentRequiredHeader))
}

func acceptsHandler(t *testing.T, accepts any) http.Handler {
	t.Helper()
	sync := false
	middleware, err := PaymentMiddleware([]Route{
		{Pattern: "GET /paid", Config: RouteConfig{Accepts: accepts}},
	}, MiddlewareConfig{
		SyncOnStart: &sync,
		Schemes: []Scheme{{Name: "exact", ParsePrice: func(price string) (string, string, map[string]any, error) {
			return price, "0xasset", nil, nil
		}}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return middleware(http.NotFoundHandler())
}

func TestAcceptsFormsBuildTheSameChallenge(t *testing.T) {
	first := PaymentOption{Scheme: "exact", Network: "eip155:84532", PayTo: "0x1", Price: "100", MaxTimeoutSeconds: 60}
	second := PaymentOption{Scheme: "exact", Network: "eip155:8453", PayTo: "0x2", Price: "200", MaxTimeoutSeconds: 60}
	raw := func(option PaymentOption) map[string]any {
		return map[string]any{
			"scheme": option.Scheme, "network": option.Network, "payTo": option.PayTo,
			"price": option.Price, "maxTimeoutSeconds": option.MaxTimeoutSeconds,
		}
	}

	groups := []struct {
		entries int
		forms   map[string]any
	}{
		{1, map[string]any{"PaymentOption": first, "map[string]any": raw(first)}},
		{2, map[string]any{"[]PaymentOption": []PaymentOption{first, second}, "[]any of maps": []any{raw(first), raw(second)}}},
	}

	for _, group := range groups {
		var want map[string]any
		var wantFrom string
		for form, accepts := range group.forms {
			status, challenge := acceptsChallenge(t, acceptsHandler(t, accepts))
			if status != http.StatusPaymentRequired {
				t.Fatalf("%s: status %d, want 402", form, status)
			}
			if want == nil {
				want, wantFrom = challenge, form
				continue
			}
			if !reflect.DeepEqual(challenge, want) {
				t.Fatalf("%s challenge %#v differs from %s challenge %#v", form, challenge, wantFrom, want)
			}
		}
		// An independent expectation, so all forms cannot drift together.
		accepts := want["accepts"].([]any)
		if len(accepts) != group.entries {
			t.Fatalf("%s: %d accepts entries, want %d", wantFrom, len(accepts), group.entries)
		}
		for index, declared := range []PaymentOption{first, second}[:group.entries] {
			entry := accepts[index].(map[string]any)
			if entry["payTo"] != declared.PayTo || entry["network"] != declared.Network || entry["amount"] != declared.Price {
				t.Fatalf("%s: accepts[%d] = %#v, want payTo %s network %s amount %s",
					wantFrom, index, entry, declared.PayTo, declared.Network, declared.Price)
			}
		}
	}
}

// A raw map is read on each request. Changing the caller's map between two
// requests changes the next challenge. Caching the options at construction
// would break this.
func TestRawAcceptsMapIsReadOnEachRequest(t *testing.T) {
	options := map[string]any{"scheme": "exact", "network": "eip155:84532", "price": "1", "payTo": "0x1"}
	handler := acceptsHandler(t, options)
	for _, price := range []string{"1", "2"} {
		options["price"] = price
		status, challenge := acceptsChallenge(t, handler)
		if status != http.StatusPaymentRequired {
			t.Fatalf("status %d, want 402", status)
		}
		amount := challenge["accepts"].([]any)[0].(map[string]any)["amount"]
		if amount != price {
			t.Fatalf("amount %v, want %s", amount, price)
		}
	}
}
