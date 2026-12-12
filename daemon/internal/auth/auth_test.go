package auth

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestScryptNodeCompatibilityVector(t *testing.T) {
	// Generated with Node.js crypto.scryptSync(N=32768, r=8, p=1, keylen=32) matching remote-access-config.ts.
	const nodeHash = "scrypt$ln=15,r=8,p=1$ASNFZ4mrze8BI0VniavN7w$qclfEeo3QY-d5eK-_h30FZWD3M-Z0hMki_QzOysyBo4"
	if !VerifyRemotePassword("wgse-poc-password-2026", nodeHash) {
		t.Fatal("VerifyRemotePassword failed on Node-generated scrypt hash")
	}
	if VerifyRemotePassword("wrong-password-2026", nodeHash) {
		t.Fatal("VerifyRemotePassword accepted wrong password")
	}
	if VerifyRemotePassword("", nodeHash) {
		t.Fatal("VerifyRemotePassword accepted empty password")
	}
}

func TestHashAndVerifyRemotePasswordRoundTrip(t *testing.T) {
	hash, err := HashRemotePassword("correct-horse-battery")
	if err != nil {
		t.Fatalf("HashRemotePassword: %v", err)
	}
	if !VerifyRemotePassword("correct-horse-battery", hash) {
		t.Fatalf("VerifyRemotePassword rejected freshly hashed password (%q)", hash)
	}
	if VerifyRemotePassword("correct-horse-batterx", hash) {
		t.Fatal("VerifyRemotePassword accepted mismatched password")
	}
	if _, err := HashRemotePassword("short"); err == nil {
		t.Fatal("expected error for short password")
	}
}

func TestLoopbackAndDesktopToken(t *testing.T) {
	req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(APITokenHeader, "secret-token")
	if !IsLocalDesktopRequest(req, "secret-token") {
		t.Fatal("expected valid IPv4 loopback desktop request")
	}

	req.RemoteAddr = "[::1]:54321"
	if !IsLocalDesktopRequest(req, "secret-token") {
		t.Fatal("expected valid IPv6 loopback desktop request")
	}

	req.RemoteAddr = "192.168.1.25:54321"
	if IsLocalDesktopRequest(req, "secret-token") {
		t.Fatal("non-loopback request must be rejected")
	}

	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(APITokenHeader, "wrong-token")
	if IsLocalDesktopRequest(req, "secret-token") {
		t.Fatal("wrong desktop token must be rejected")
	}
}

func TestSessionStoreAndDuplicateCookieRejection(t *testing.T) {
	store := NewSessionStore()
	cookieVal, sess, err := store.Create()
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	cookieName := SessionCookieName(48123)
	if cookieName != "wgse_session_48123" {
		t.Fatalf("unexpected cookieName %q", cookieName)
	}

	req := httptest.NewRequest(http.MethodGet, "/api/remote-access/status", nil)
	req.AddCookie(BuildSessionCookie(cookieName, cookieVal, false, false))
	got, ok := store.AuthenticateRequest(req, cookieName)
	if !ok || got.ID != sess.ID {
		t.Fatalf("AuthenticateRequest failed: ok=%v got=%+v", ok, got)
	}

	// Duplicate cookies must be rejected (matches remote-access.ts).
	req.AddCookie(BuildSessionCookie(cookieName, cookieVal, false, false))
	if _, ok := store.AuthenticateRequest(req, cookieName); ok {
		t.Fatal("expected duplicate session cookies to be rejected")
	}

	store.Revoke(sess.ID)
	if _, ok := store.Validate(cookieVal); ok {
		t.Fatal("revoked session should not validate")
	}
}

func TestRemoteSessionAllowedRoutes(t *testing.T) {
	if !IsRemoteSessionAllowedRoute(http.MethodGet, "/api/next/library") {
		t.Fatal("expected GET /api/next/library to be allowed")
	}
	if IsRemoteSessionAllowedRoute(http.MethodPost, "/api/path/pick") {
		t.Fatal("POST /api/path/pick must not be allowed for remote sessions")
	}
	if IsRemoteSessionAllowedRoute(http.MethodPost, "/v1/ops/align") {
		t.Fatal("POST /v1/ops/align must not be allowed for remote sessions")
	}
}
