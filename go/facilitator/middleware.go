// Package facilitator is the net/http seller middleware.
//
// github.com/coinbase/x402/go resolves to module github.com/x402-foundation/x402/go
// and requires Go 1.24. This module stays on Go 1.23, so the v2 challenge,
// verify, and settle wire behaviour lives here instead of that dependency.
package facilitator

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

const syncRetryFloor = 30 * time.Second

// supportedTTL bounds how long a successful /supported result is reused.
const supportedTTL = 6 * time.Hour

// constructionWarnThreshold is how many constructions a process may make
// before one warning tells the seller to construct the middleware once.
const constructionWarnThreshold = 10

// /supported is also the identity handshake: a call with a valid key makes the
// facilitator record an sdk_handshake. A seller that builds the middleware per
// request would otherwise handshake per request, so the result is shared per
// process for each (url, handshake headers) key. A success is reused for
// supportedTTL; a failure for syncRetryFloor, so an outage cannot turn
// construction rate into facilitator request rate.
type sharedSupported struct {
	mu  sync.Mutex
	at  time.Time
	err error
}

var (
	sharedSupportedMu sync.Mutex
	sharedSupportedBy = map[string]*sharedSupported{}
	constructions     int
)

func resetSharedSupported() {
	sharedSupportedMu.Lock()
	defer sharedSupportedMu.Unlock()
	sharedSupportedBy = map[string]*sharedSupported{}
	constructions = 0
}

func noteConstruction() {
	sharedSupportedMu.Lock()
	constructions++
	warnNow := constructions == constructionWarnThreshold+1
	sharedSupportedMu.Unlock()
	if warnNow {
		warn(fmt.Sprintf("the payment middleware was constructed more than %d times. Construct it once at startup and reuse it; do not build it per request.", constructionWarnThreshold))
	}
}

// supportedKey identifies one handshake: the facilitator and the headers it sees.
func supportedKey(url string, headers map[string]string) string {
	names := make([]string, 0, len(headers))
	for name := range headers {
		names = append(names, name)
	}
	sort.Strings(names)
	var b strings.Builder
	b.WriteString(url)
	for _, name := range names {
		b.WriteString("\n" + name + ": " + headers[name])
	}
	return b.String()
}

func (g *paymentGate) getSupported(ctx context.Context) error {
	sharedSupportedMu.Lock()
	entry := sharedSupportedBy[g.syncKey]
	if entry == nil {
		entry = &sharedSupported{}
		sharedSupportedBy[g.syncKey] = entry
	}
	sharedSupportedMu.Unlock()

	entry.mu.Lock()
	defer entry.mu.Unlock()
	if !entry.at.IsZero() {
		age := nowFunc().Sub(entry.at)
		if entry.err != nil && age < syncRetryFloor {
			return entry.err
		}
		if entry.err == nil && age < supportedTTL {
			return nil
		}
	}
	_, err := g.client.GetSupported(ctx)
	entry.at, entry.err = nowFunc(), err
	return err
}

// nowFunc is the clock for facilitator re-sync. Tests replace it.
var nowFunc = time.Now

// Route is one protected route in declaration order. The first match wins.
type Route struct {
	Pattern string
	Config  RouteConfig
}

// RouteConfig is one protected route. Type is consumed into the reserved tag
// and is not forwarded. Extension values may be static objects or callbacks.
type RouteConfig struct {
	// Accepts is the route's payment options. It takes one of these forms:
	//
	//	PaymentOption, []PaymentOption          (typed)
	//	map[string]any, []any of map[string]any (raw, with keys scheme,
	//	                                         network, payTo, price,
	//	                                         maxTimeoutSeconds, extra)
	//
	// A typed value is copied when the middleware is built (its Extra map is
	// shared, not copied). A raw map is read again on each request, so a
	// change to the caller's map after construction changes later 402
	// challenges.
	Accepts     any
	Description string
	MimeType    string
	ServiceName string
	Tags        []string
	IconURL     string
	Type        string
	Extensions  map[string]any
	Resource    string
}

// RequestExtension builds one extension value for the current request.
type RequestExtension func(*http.Request) (any, error)

// ResumeVerifiedPayment restores a previously verified payment. The caller
// must bind the result to the signed payload. The SDK does not authenticate it.
type ResumeVerifiedPayment func(*http.Request, map[string]any) (map[string]any, bool)

// MiddlewareConfig is the net/http seller middleware configuration.
type MiddlewareConfig struct {
	APIKey            string
	APIKeySet         bool
	Facilitator       *Config
	Schemes           []Scheme
	SyncOnStart       *bool
	Resume            ResumeVerifiedPayment
	CreateAuthHeaders func() (map[string]any, error)
	Name              string
	Type              string
	Tags              []string
	IconURL           string
	ProductID         string
	ManifestHash      string
	Dimensions        []string
}

// PaymentMiddleware returns net/http seller middleware. The adapter name is nethttp.
// Routes are matched in slice order. The first match wins. A duplicate pattern is an error.
// A configuration error is returned. It is never replaced with the production facilitator.
//
//	middleware, err := PaymentMiddleware([]Route{
//		{Pattern: "/api/premium", Config: RouteConfig{Accepts: PaymentOption{Scheme: "exact", Network: "eip155:84532", Price: "$1.00", PayTo: "0x1"}}},
//		{Pattern: "/api/*", Config: RouteConfig{Accepts: PaymentOption{Scheme: "exact", Network: "eip155:84532", Price: "$0.01", PayTo: "0x1"}}},
//	}, MiddlewareConfig{
//		Facilitator: &Config{URL: "https://x402.weft.network"},
//		Schemes:     []Scheme{{Name: "exact", Network: "eip155:84532", ParsePrice: parseUSDC}},
//	})
//
// The specific route comes first, because the first match wins. Each scheme
// needs a ParsePrice; ExamplePaymentMiddleware shows a full one.
//
// The raw map form, for example Accepts: map[string]any{"scheme": "exact",
// "price": "$0.01", "payTo": "0x1"}, is still supported.
func PaymentMiddleware(routes []Route, cfg MiddlewareConfig) (func(http.Handler) http.Handler, error) {
	declaration := declarationMap(cfg)
	applied := applyRoutesInOrder(routes, declaration)
	compiled, err := compileRoutes(applied)
	if err != nil {
		return nil, err
	}
	if err := refuseBeforeHandlerFlows(cfg.Schemes); err != nil {
		return nil, err
	}
	if err := refuseRoutePaymentFlows(compiled, cfg.Schemes); err != nil {
		return nil, err
	}
	noteConstruction()
	facilitator, derived := facilitatorConfig(cfg, declaration)
	client, err := NewFacilitatorClient(facilitator)
	if err != nil {
		return nil, err
	}
	syncOnStart := true
	if cfg.SyncOnStart != nil {
		syncOnStart = *cfg.SyncOnStart
	}
	gate := &paymentGate{
		routes:      compiled,
		client:      client,
		syncKey:     supportedKey(client.URL(), derived.Supported),
		schemes:     cfg.Schemes,
		syncOnStart: syncOnStart,
		resume:      cfg.Resume,
	}
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			gate.serve(w, r, next)
		})
	}, nil
}

type paymentGate struct {
	routes      []compiledRoute
	client      *HTTPFacilitatorClient
	syncKey     string
	schemes     []Scheme
	syncOnStart bool
	resume      ResumeVerifiedPayment

	mu       sync.Mutex
	synced   bool
	syncing  bool
	lastFail time.Time
	booted   bool
}

func (g *paymentGate) serve(w http.ResponseWriter, r *http.Request, next http.Handler) {
	matched := matchRoute(g.routes, r.Method, r.URL.EscapedPath())
	if matched == nil {
		next.ServeHTTP(w, r)
		return
	}
	g.ensureSync(r.Context())
	extensions := resolveExtensions(matched.config["extensions"], r)
	requirements, err := g.requirements(matched.config, r)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	resource := resourceInfo(matched.config, r)
	header := paymentHeader(r)
	if header == "" {
		writePaymentRequired(w, resource, requirements, extensions, "Payment required")
		return
	}
	payload, err := decodePaymentHeader(header)
	requirement, ok := findMatchingRequirement(requirements, payload)
	if err != nil || !ok {
		writePaymentRequired(w, resource, requirements, extensions, "No matching payment requirements")
		return
	}
	if extensionEchoMismatch(extensions, payload) {
		writePaymentRequired(w, resource, requirements, extensions, "extension_echo_mismatch")
		return
	}
	if resumed, resumedOK := g.resumePayment(r, payload); resumedOK {
		payload = resumed
	} else if err := g.verify(r.Context(), payload, requirement); err != nil {
		if IsFacilitatorUnavailable(err.Error()) {
			writeFacilitatorUnavailable(w)
			return
		}
		writePaymentRequired(w, resource, requirements, extensions, err.Error())
		return
	}
	buffered := &bufferedResponse{header: make(http.Header), code: http.StatusOK}
	next.ServeHTTP(buffered, r)
	if buffered.code >= 400 {
		stripUnsafeFailureHeaders(buffered.header)
		buffered.flush(w, nil)
		return
	}
	requirement, err = applySettlementOverride(buffered.header.Get(settlementOverrides), requirement, findScheme(g.schemes, stringOr(requirement["scheme"]), stringOr(requirement["network"])))
	if err != nil {
		writePaymentRequired(w, resource, requirements, extensions, err.Error())
		return
	}
	settled, err := g.settle(r.Context(), payload, requirement, r.Method)
	if err != nil {
		if IsFacilitatorUnavailable(err.Error()) {
			writeFacilitatorUnavailable(w)
			return
		}
		writePaymentRequired(w, resource, requirements, extensions, err.Error())
		return
	}
	extra := map[string]string{}
	if settled != nil {
		encoded, encErr := encodePaymentRequired(settled)
		if encErr == nil {
			extra[paymentResponseHeader] = encoded
		}
	}
	existing := buffered.header.Get("Cache-Control")
	extra["Cache-Control"] = withPrivateCacheControl(existing)
	buffered.header.Del(settlementOverrides)
	buffered.flush(w, extra)
}

func (g *paymentGate) ensureSync(ctx context.Context) {
	if !g.syncOnStart || g.client == nil {
		return
	}
	g.mu.Lock()
	if !g.booted {
		g.booted = true
		g.mu.Unlock()
		g.sync(ctx)
		return
	}
	shouldRetry := !g.synced && !g.syncing && nowFunc().Sub(g.lastFail) >= syncRetryFloor
	g.mu.Unlock()
	if shouldRetry {
		go g.sync(context.Background())
	}
}

func (g *paymentGate) sync(ctx context.Context) {
	g.mu.Lock()
	if g.syncing {
		g.mu.Unlock()
		return
	}
	g.syncing = true
	g.mu.Unlock()
	err := g.getSupported(ctx)
	g.mu.Lock()
	g.syncing = false
	if err != nil {
		g.lastFail = nowFunc()
		g.mu.Unlock()
		warn("facilitator sync failed; payment-protected routes degrade until a later attempt succeeds: " + err.Error())
		return
	}
	g.synced = true
	g.mu.Unlock()
}

func (g *paymentGate) verify(ctx context.Context, payload map[string]any, requirements map[string]any) error {
	resp, err := g.client.Verify(ctx, payload, requirements)
	if err != nil {
		return err
	}
	if resp == nil || !resp.Valid {
		if resp != nil && resp.InvalidReason != "" {
			return fmt.Errorf("%s", resp.InvalidReason)
		}
		return fmt.Errorf("Payment verification failed")
	}
	return nil
}

func (g *paymentGate) settle(ctx context.Context, payload, requirements map[string]any, method string) (map[string]any, error) {
	paid := map[string]any{}
	for key, value := range payload {
		paid[key] = value
	}
	if method != "" {
		paid["httpMethod"] = strings.ToUpper(method)
	}
	resp, err := g.client.Settle(ctx, paid, requirements)
	if pendingSettlement(resp) {
		resp, err = g.client.Settle(ctx, paid, requirements)
	}
	if err != nil {
		return nil, err
	}
	if resp == nil || !resp.Success {
		reason := ""
		if resp != nil {
			reason = resp.ErrorReason
		}
		if reason == "" {
			reason = "Settlement failed"
		}
		return nil, fmt.Errorf("%s", reason)
	}
	return map[string]any{
		"success":     resp.Success,
		"transaction": resp.TxHash,
		"network":     resp.Network,
	}, nil
}

func (g *paymentGate) resumePayment(r *http.Request, payload map[string]any) (map[string]any, bool) {
	if g.resume == nil || payload == nil {
		return nil, false
	}
	version, _ := payload["x402Version"].(float64)
	if int(version) != 2 {
		return nil, false
	}
	if _, ok := payload["accepted"]; !ok {
		return nil, false
	}
	return g.resume(r, payload)
}

func (g *paymentGate) requirements(config map[string]any, r *http.Request) ([]map[string]any, error) {
	options := normalizeOptions(config["accepts"])
	var out []map[string]any
	for _, option := range options {
		scheme := findScheme(g.schemes, option.Scheme, option.Network)
		if scheme == nil || scheme.ParsePrice == nil {
			return nil, fmt.Errorf("no scheme implementation registered for %s on %s", option.Scheme, option.Network)
		}
		amount, asset, extra, err := scheme.ParsePrice(option.Price)
		if err != nil {
			return nil, err
		}
		if extra == nil {
			extra = map[string]any{}
		}
		for key, value := range option.Extra {
			extra[key] = value
		}
		timeout := option.MaxTimeoutSeconds
		if timeout == 0 {
			timeout = 300
		}
		out = append(out, map[string]any{
			"scheme":            option.Scheme,
			"network":           option.Network,
			"amount":            amount,
			"asset":             asset,
			"payTo":             option.PayTo,
			"maxTimeoutSeconds": timeout,
			"extra":             extra,
		})
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("route has no payment options")
	}
	return out, nil
}

func writePaymentRequired(w http.ResponseWriter, resource map[string]any, accepts []map[string]any, extensions map[string]any, reason string) {
	body := map[string]any{
		"x402Version": 2,
		"resource":    resource,
		"accepts":     accepts,
	}
	if reason != "" {
		body["error"] = reason
	}
	if len(extensions) > 0 {
		body["extensions"] = extensions
	}
	encoded, err := encodePaymentRequired(body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set(paymentRequiredHeader, encoded)
	w.Header().Set("Cache-Control", paymentRequiredCache)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusPaymentRequired)
	_, _ = w.Write([]byte("{}"))
}

func resourceInfo(config map[string]any, r *http.Request) map[string]any {
	url := requestResourceURL(r)
	if value, ok := config["resource"].(string); ok && value != "" {
		url = value
	}
	info := map[string]any{
		"url":         url,
		"description": stringOr(config["description"]),
		"mimeType":    stringOr(config["mimeType"]),
	}
	if name, ok := config["serviceName"].(string); ok && name != "" {
		info["serviceName"] = name
	}
	if icon, ok := config["iconUrl"].(string); ok && icon != "" {
		info["iconUrl"] = icon
	}
	if tags, ok := config["tags"].([]string); ok && len(tags) > 0 {
		info["tags"] = tags
	}
	if tags, ok := config["tags"].([]any); ok && len(tags) > 0 {
		info["tags"] = tags
	}
	return info
}

func resolveExtensions(value any, r *http.Request) map[string]any {
	source, _ := value.(map[string]any)
	if source == nil {
		return nil
	}
	out := map[string]any{}
	for key, item := range source {
		out[key] = item
	}
	sink := createWarn()
	for key, item := range source {
		call, ok := requestExtension(item, r)
		if !ok {
			continue
		}
		shipped := EnrichDynamicExtension(key, call, out, true, sink)
		if shipped != nil {
			out[key] = shipped
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func requestExtension(value any, r *http.Request) (DynamicExtension, bool) {
	switch fn := value.(type) {
	case RequestExtension:
		return func() (any, error) { return fn(r) }, true
	case func(*http.Request) (any, error):
		return func() (any, error) { return fn(r) }, true
	case func(*http.Request) any:
		return func() (any, error) { return fn(r), nil }, true
	default:
		return asDynamic(value)
	}
}

func normalizeOptions(value any) []PaymentOption {
	switch typed := value.(type) {
	case PaymentOption:
		return []PaymentOption{typed}
	case []PaymentOption:
		return typed
	case map[string]any:
		return []PaymentOption{optionFromMap(typed)}
	case []any:
		var out []PaymentOption
		for _, item := range typed {
			if mapped, ok := item.(map[string]any); ok {
				out = append(out, optionFromMap(mapped))
			}
		}
		return out
	default:
		return nil
	}
}

func optionFromMap(value map[string]any) PaymentOption {
	timeout := 0
	switch typed := value["maxTimeoutSeconds"].(type) {
	case float64:
		timeout = int(typed)
	case int:
		timeout = typed
	}
	extra, _ := value["extra"].(map[string]any)
	return PaymentOption{
		Scheme:            stringOr(value["scheme"]),
		Network:           stringOr(value["network"]),
		PayTo:             stringOr(value["payTo"]),
		Price:             stringOr(value["price"]),
		MaxTimeoutSeconds: timeout,
		Extra:             extra,
	}
}

func findScheme(schemes []Scheme, name, network string) *Scheme {
	for i := range schemes {
		if schemes[i].Name == name && (schemes[i].Network == "" || schemes[i].Network == network) {
			return &schemes[i]
		}
	}
	return nil
}

func applyRoutesInOrder(routes []Route, declaration map[string]any) []orderedRoute {
	out := make([]orderedRoute, 0, len(routes))
	for _, route := range routes {
		applied := ApplyProductIdentity(routeToMap(route.Config), declaration)
		item, _ := applied.(map[string]any)
		if item == nil {
			item = map[string]any{}
		}
		out = append(out, orderedRoute{pattern: route.Pattern, config: item})
	}
	return out
}

func routeToMap(route RouteConfig) map[string]any {
	item := map[string]any{"accepts": acceptsToAny(route.Accepts)}
	if route.Description != "" {
		item["description"] = route.Description
	}
	if route.MimeType != "" {
		item["mimeType"] = route.MimeType
	}
	if route.ServiceName != "" {
		item["serviceName"] = route.ServiceName
	}
	if route.IconURL != "" {
		item["iconUrl"] = route.IconURL
	}
	if route.Type != "" {
		item["type"] = route.Type
	}
	if route.Resource != "" {
		item["resource"] = route.Resource
	}
	if len(route.Tags) > 0 {
		item["tags"] = route.Tags
	}
	if route.Extensions != nil {
		item["extensions"] = route.Extensions
	}
	return item
}

func acceptsToAny(value any) any {
	switch typed := value.(type) {
	case PaymentOption:
		return optionToMap(typed)
	case []PaymentOption:
		var out []any
		for _, option := range typed {
			out = append(out, optionToMap(option))
		}
		return out
	default:
		return value
	}
}

func optionToMap(option PaymentOption) map[string]any {
	out := map[string]any{
		"scheme":  option.Scheme,
		"network": option.Network,
		"payTo":   option.PayTo,
		"price":   option.Price,
	}
	if option.MaxTimeoutSeconds != 0 {
		out["maxTimeoutSeconds"] = option.MaxTimeoutSeconds
	}
	if option.Extra != nil {
		out["extra"] = option.Extra
	}
	return out
}

func declarationMap(cfg MiddlewareConfig) map[string]any {
	out := map[string]any{}
	if cfg.Name != "" {
		out["name"] = cfg.Name
	}
	if cfg.Type != "" {
		out["type"] = cfg.Type
	}
	if len(cfg.Tags) > 0 {
		tags := make([]any, len(cfg.Tags))
		for i, tag := range cfg.Tags {
			tags[i] = tag
		}
		out["tags"] = tags
	}
	if cfg.IconURL != "" {
		out["iconUrl"] = cfg.IconURL
	}
	if cfg.ProductID != "" {
		out["productId"] = cfg.ProductID
	}
	if cfg.ManifestHash != "" {
		out["manifestHash"] = cfg.ManifestHash
	}
	if len(cfg.Dimensions) > 0 {
		dims := make([]any, len(cfg.Dimensions))
		for i, dimension := range cfg.Dimensions {
			dims[i] = dimension
		}
		out["dimensions"] = dims
	}
	return out
}

func facilitatorConfig(cfg MiddlewareConfig, declaration map[string]any) (*Config, AuthHeaders) {
	base := cfg.Facilitator
	if base == nil {
		base = &Config{}
	}
	derived := BuildFacilitatorAuthHeaders(AdapterName, cfg.APIKey, cfg.APIKeySet || cfg.APIKey != "", declaration)
	copied := *base
	seller := cfg.CreateAuthHeaders
	copied.Auth = func(path string) (map[string]string, error) {
		var sellerHeaders map[string]any
		if seller != nil {
			var err error
			sellerHeaders, err = seller()
			if err != nil {
				return nil, err
			}
			if err := AssertPathKeyedAuthHeaders(sellerHeaders); err != nil {
				return nil, err
			}
		}
		selected := derived.Supported
		switch path {
		case "settle":
			selected = derived.Settle
		case "verify":
			selected = derived.Verify
		}
		var sellerPath map[string]string
		if raw, ok := sellerHeaders[path].(map[string]any); ok {
			sellerPath = stringMap(raw)
		}
		if raw, ok := sellerHeaders[path].(map[string]string); ok {
			sellerPath = raw
		}
		return MergeSellerWins(selected, sellerPath), nil
	}
	return &copied, derived
}

func stringMap(value map[string]any) map[string]string {
	out := map[string]string{}
	for key, item := range value {
		if text, ok := item.(string); ok {
			out[key] = text
		}
	}
	return out
}

func stringOr(value any) string {
	text, _ := value.(string)
	return text
}

type bufferedResponse struct {
	header http.Header
	code   int
	body   bytes.Buffer
	wrote  bool
}

func (b *bufferedResponse) Header() http.Header { return b.header }

func (b *bufferedResponse) WriteHeader(code int) {
	if b.wrote {
		return
	}
	b.code = code
	b.wrote = true
}

func (b *bufferedResponse) Write(p []byte) (int, error) {
	if !b.wrote {
		b.WriteHeader(http.StatusOK)
	}
	return b.body.Write(p)
}

var publicCacheDirective = regexp.MustCompile(`(?i)\bpublic\b`)

func stripUnsafeFailureHeaders(header http.Header) {
	header.Del(settlementOverrides)
	header.Del("Location")
	header.Del("Set-Cookie")
	if publicCacheDirective.MatchString(header.Get("Cache-Control")) {
		header.Del("Cache-Control")
	}
}

func (b *bufferedResponse) flush(w http.ResponseWriter, extra map[string]string) {
	for name, values := range b.header {
		for _, value := range values {
			w.Header().Add(name, value)
		}
	}
	for name, value := range extra {
		w.Header().Set(name, value)
	}
	code := b.code
	if code == 0 {
		code = http.StatusOK
	}
	w.WriteHeader(code)
	_, _ = w.Write(b.body.Bytes())
}
