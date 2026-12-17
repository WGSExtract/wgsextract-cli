package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestDesktopExactAPIRoutesCanonicalTableZeroDrift(t *testing.T) {
	if len(desktopExactAPIRoutes) == 0 {
		t.Fatal("desktopExactAPIRoutes must not be empty")
	}

	seen := make(map[string]map[string]bool, len(desktopExactAPIRoutes))
	for _, rt := range desktopExactAPIRoutes {
		if rt.method == "" || rt.path == "" || rt.handler == nil {
			t.Fatalf("incomplete route registration: %+v", rt)
		}
		if seen[rt.path] == nil {
			seen[rt.path] = make(map[string]bool)
		}
		if seen[rt.path][rt.method] {
			t.Fatalf("duplicate route registration: %s %s", rt.method, rt.path)
		}
		seen[rt.path][rt.method] = true

		indexed, ok := desktopExactAPIRouteIndex[rt.path][rt.method]
		if !ok || indexed.handler == nil || indexed.publicAuth != rt.publicAuth {
			t.Fatalf("index mismatch for %s %s", rt.method, rt.path)
		}
	}
	if len(desktopExactAPIRouteIndex) != len(seen) {
		t.Fatalf("index path count %d != route table unique path count %d", len(desktopExactAPIRouteIndex), len(seen))
	}

	// Verify publicAuth flags match the three auth bootstrap routes and nothing else.
	wantPublic := map[string]bool{
		http.MethodGet + " /api/remote-access/status":  true,
		http.MethodPost + " /api/remote-access/login":  true,
		http.MethodPost + " /api/remote-access/logout": true,
	}
	for _, rt := range desktopExactAPIRoutes {
		key := rt.method + " " + rt.path
		if rt.publicAuth != wantPublic[key] {
			t.Fatalf("publicAuth mismatch for %s: got %v want %v", key, rt.publicAuth, wantPublic[key])
		}
	}

	srv, err := New(Config{APIToken: "test-token"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()
	srv.SetListenPort(18080)

	// Every registered exact route must return 405 method_not_allowed for a disallowed method.
	for path, allowed := range seen {
		disallowed := http.MethodPut
		if !allowed[http.MethodGet] {
			disallowed = http.MethodGet
		} else if !allowed[http.MethodPost] {
			disallowed = http.MethodPost
		}
		req := httptest.NewRequest(disallowed, "http://127.0.0.1:18080"+path, nil)
		req.RemoteAddr = "127.0.0.1:54321"
		req.Host = "127.0.0.1:18080"
		req.Header.Set(auth.APITokenHeader, "test-token")
		if disallowed == http.MethodPost || disallowed == http.MethodPut {
			req.Header.Set("Content-Type", "application/json")
		}
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusMethodNotAllowed {
			t.Fatalf("%s %s: expected 405 Method Not Allowed, got %d body=%s", disallowed, path, rec.Code, rec.Body.String())
		}
		var body map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatalf("%s %s: invalid JSON error body: %v", disallowed, path, err)
		}
		if body["code"] != "method_not_allowed" {
			t.Fatalf("%s %s: expected code=method_not_allowed, got %+v", disallowed, path, body)
		}
	}

	// Unknown /api/* routes must still return 404 not_found for GET, POST, and PUT.
	for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPut} {
		req := httptest.NewRequest(method, "http://127.0.0.1:18080/api/does-not-exist", nil)
		req.RemoteAddr = "127.0.0.1:54321"
		req.Host = "127.0.0.1:18080"
		req.Header.Set(auth.APITokenHeader, "test-token")
		if method == http.MethodPost || method == http.MethodPut {
			req.Header.Set("Content-Type", "application/json")
		}
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("%s /api/does-not-exist: expected 404, got %d body=%s", method, rec.Code, rec.Body.String())
		}
	}
}
