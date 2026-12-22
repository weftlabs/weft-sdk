package facilitator_test

import "testing"

func TestExampleParseUSDC(t *testing.T) {
	for price, want := range map[string]string{"$1.00": "1000000", "$0.01": "10000", "2": "2000000", "$0.000001": "1"} {
		if got, _, _, err := parseUSDC(price); err != nil || got != want {
			t.Fatalf("parseUSDC(%q) = %q, %v; want %q", price, got, err, want)
		}
	}
	for _, price := range []string{"$0.0000001", "$-0.01", "$0", "$", "$1.2.3", "$1e3", "", "$.5"} {
		if got, _, _, err := parseUSDC(price); err == nil {
			t.Fatalf("parseUSDC(%q) = %q, want an error", price, got)
		}
	}
}
