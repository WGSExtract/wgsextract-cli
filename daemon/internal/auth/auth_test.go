package auth

import (
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// FastTestPasswordCrypto returns a deterministic, Node-format-valid password hasher/verifier
// for non-crypto unit and integration tests under -race.
func FastTestPasswordCrypto() PasswordCrypto {
	hashFn := func(password string) (string, error) {
		if err := ValidateRemotePassword(password); err != nil {
			return "", err
		}
		salt := []byte("0123456789abcdef")
		sum := sha256.Sum256(append([]byte("fast-test:"), []byte(password)...))
		return fmt.Sprintf(
			"scrypt$ln=15,r=8,p=1$%s$%s",
			base64.RawURLEncoding.EncodeToString(salt),
			base64.RawURLEncoding.EncodeToString(sum[:]),
		), nil
	}
	return PasswordCrypto{
		Hash: hashFn,
		Verify: func(password, storedHash string) bool {
			expected, err := hashFn(password)
			return err == nil && expected == storedHash
		},
	}
}

func TestScryptNodeCompatibilityVector(t *testing.T) {
	// Generated with Node.js crypto.scryptSync(N=32768, r=8, p=1, keylen=32) matching remote-access-config.ts.
	const nodeHash = "scrypt$ln=15,r=8,p=1$ASNFZ4mrze8BI0VniavN7w$qclfEeo3QY-d5eK-_h30FZWD3M-Z0hMki_QzOysyBo4"
	if !IsValidPasswordHash(nodeHash) {
		t.Fatal("IsValidPasswordHash rejected valid Node scrypt hash")
	}
	if !VerifyRemotePassword("wgse-poc-password-2026", nodeHash) {
		t.Fatal("VerifyRemotePassword failed on Node-generated scrypt hash")
	}
	if VerifyRemotePassword("wrong-password-2026", nodeHash) {
		t.Fatal("VerifyRemotePassword accepted wrong password")
	}
	if VerifyRemotePassword("", nodeHash) {
		t.Fatal("VerifyRemotePassword accepted empty password")
	}
	if _, err := HashRemotePassword("short"); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected ErrInvalidPassword for short password, got %v", err)
	}
	if _, err := HashRemotePassword("bad\x00password"); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected ErrInvalidPassword for NUL byte, got %v", err)
	}
}

func TestRemoteAccessConfigTOMLRoundTripAndPermissions(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.toml")
	initial := strings.Join([]string{
		`mygenomes_library = "/data/library"`,
		``,
		`[server]`,
		`remote_port = 48100`,
		`allowed_hosts = ["192.0.2.10", "example.test", "*.bad.example"]`,
		``,
	}, "\n")
	if err := os.WriteFile(cfgPath, []byte(initial), 0o644); err != nil {
		t.Fatalf("write initial config: %v", err)
	}

	crypto := FastTestPasswordCrypto()
	hash, err := crypto.HashPassword("super-secret-pw")
	if err != nil {
		t.Fatalf("HashPassword: %v", err)
	}
	if err := WriteRemoteAccessConfig(cfgPath, true, hash); err != nil {
		t.Fatalf("WriteRemoteAccessConfig enable: %v", err)
	}

	if runtime.GOOS != "windows" {
		info, err := os.Stat(cfgPath)
		if err != nil {
			t.Fatalf("stat config: %v", err)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Fatalf("expected 0600 permissions for enabled config.toml, got %o", perm)
		}
	}

	cfg, err := ReadRemoteAccessConfig(cfgPath)
	if err != nil {
		t.Fatalf("ReadRemoteAccessConfig: %v", err)
	}
	if !cfg.Enabled || cfg.PasswordHash != hash || cfg.RemotePort != 48100 {
		t.Fatalf("unexpected parsed config: %+v", cfg)
	}
	if len(cfg.AllowedHosts) != 2 || cfg.AllowedHosts[0] != "192.0.2.10" || cfg.AllowedHosts[1] != "example.test" {
		t.Fatalf("unexpected AllowedHosts: %+v", cfg.AllowedHosts)
	}

	// Ensure unrelated keys were preserved.
	raw, _ := os.ReadFile(cfgPath)
	if !strings.Contains(string(raw), `mygenomes_library = "/data/library"`) {
		t.Fatalf("WriteRemoteAccessConfig dropped unrelated key: %s", raw)
	}

	// Disable and re-read.
	if err := WriteRemoteAccessConfig(cfgPath, false, ""); err != nil {
		t.Fatalf("WriteRemoteAccessConfig disable: %v", err)
	}
	cfg2, err := ReadRemoteAccessConfig(cfgPath)
	if err != nil {
		t.Fatalf("ReadRemoteAccessConfig after disable: %v", err)
	}
	if cfg2.Enabled || cfg2.PasswordHash != "" || cfg2.RemotePort != 48100 {
		t.Fatalf("unexpected disabled config: %+v", cfg2)
	}
}

func TestLoopbackCookieTrustBoundary2647(t *testing.T) {
	const desktopPort = 48120
	const remotePort = 48121
	const cookieVal = "0123456789abcdef0123456789abcdef.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

	// 1. Direct loopback desktop request carrying a port-shared wgse_session cookie
	// MUST remain a trusted local desktop request (#2647).
	desktopReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:48120/next/", nil)
	desktopReq.Host = "127.0.0.1:48120"
	desktopReq.RemoteAddr = "127.0.0.1:54321"
	desktopReq.AddCookie(BuildSessionCookie(cookieVal, false, false))
	desktopReq = WithLocalPort(desktopReq, desktopPort)

	if !IsLocalDesktopRequest(desktopReq, desktopPort) {
		t.Fatal("direct loopback desktop request with wgse_session cookie lost local desktop trust (#2647)")
	}
	if !IsTrustedDesktopRequest(desktopReq, desktopPort) {
		t.Fatal("direct loopback desktop request with wgse_session cookie lost trusted desktop status (#2647)")
	}
	if HasRemoteSessionCookie(desktopReq, desktopPort) {
		t.Fatal("direct loopback desktop request must not set HasRemoteSessionCookie (#2647)")
	}

	// 2. Remote-listener request on loopback with wgse_session cookie is NOT local desktop.
	remoteReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:48121/api/next/library", nil)
	remoteReq.Host = "127.0.0.1:48121"
	remoteReq.RemoteAddr = "127.0.0.1:54322"
	remoteReq.AddCookie(BuildSessionCookie(cookieVal, false, false))
	remoteReq = WithLocalPort(WithRemoteListener(remoteReq), remotePort)

	if IsLocalDesktopRequest(remoteReq, remotePort) || IsTrustedDesktopRequest(remoteReq, remotePort) {
		t.Fatal("remote listener request must never be treated as local desktop")
	}
	if !HasRemoteSessionCookie(remoteReq, remotePort) {
		t.Fatal("remote listener request with wgse_session cookie must set HasRemoteSessionCookie")
	}

	// 3. Forwarded request on desktop port is NOT local desktop.
	fwdReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:48120/next/", nil)
	fwdReq.Host = "127.0.0.1:48120"
	fwdReq.RemoteAddr = "127.0.0.1:54323"
	fwdReq.Header.Set("X-Forwarded-Proto", "https")
	fwdReq.AddCookie(BuildSessionCookie(cookieVal, false, false))
	fwdReq = WithLocalPort(fwdReq, desktopPort)

	if IsLocalDesktopRequest(fwdReq, desktopPort) || IsTrustedDesktopRequest(fwdReq, desktopPort) {
		t.Fatal("forwarded request must never be treated as local desktop")
	}
	if !HasRemoteSessionCookie(fwdReq, desktopPort) {
		t.Fatal("forwarded request with wgse_session cookie must set HasRemoteSessionCookie")
	}
}

func TestGuardRequestHostOriginCSRFAndContentType(t *testing.T) {
	token := strings.Repeat("t", 32)
	const port = 48120

	// Bad Host -> 403 bad_host
	req := httptest.NewRequest(http.MethodGet, "http://evil.example:48120/api/remote-access/status", nil)
	req.Host = "evil.example:48120"
	if err := GuardRequest(req, "/api/remote-access/status", GuardOptions{APIToken: token, ListenPort: port, AllowPublicAuth: true}); err == nil || err.Code != "bad_host" {
		t.Fatalf("expected bad_host, got %+v", err)
	}

	// Bad Origin -> 403 bad_origin
	req = httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48120/api/remote-access/login", nil)
	req.Host = "127.0.0.1:48120"
	req.Header.Set("Origin", "http://evil.example:48120")
	req.Header.Set("Content-Type", "application/json")
	if err := GuardRequest(req, "/api/remote-access/login", GuardOptions{APIToken: token, ListenPort: port, AllowPublicAuth: true}); err == nil || err.Code != "bad_origin" {
		t.Fatalf("expected bad_origin, got %+v", err)
	}

	// Missing JSON Content-Type on POST -> 415 unsupported_media_type
	req = httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48120/api/remote-access/login", nil)
	req.Host = "127.0.0.1:48120"
	req.Header.Set("Origin", "http://127.0.0.1:48120")
	req.Header.Set("Content-Type", "text/plain")
	if err := GuardRequest(req, "/api/remote-access/login", GuardOptions{APIToken: token, ListenPort: port, AllowPublicAuth: true}); err == nil || err.Code != "unsupported_media_type" {
		t.Fatalf("expected unsupported_media_type, got %+v", err)
	}

	// Desktop token rejected on remote listener -> 401 unauthorized
	req = WithRemoteListener(httptest.NewRequest(http.MethodGet, "http://127.0.0.1:48121/v1/health", nil))
	req.Host = "127.0.0.1:48121"
	req.Header.Set(APITokenHeader, token)
	if err := GuardRequest(req, "/v1/health", GuardOptions{APIToken: token, ListenPort: 48121}); err == nil || err.Code != "unauthorized" {
		t.Fatalf("expected desktop token rejection on remote listener, got %+v", err)
	}

	// Remote session allowed vs forbidden route
	sess := &SessionSummary{ID: "0123456789abcdef0123456789abcdef"}
	req = WithRemoteListener(httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48121/api/next/library", nil))
	req.Host = "192.0.2.10:48121"
	if err := GuardRequest(req, "/api/next/library", GuardOptions{
		APIToken:      token,
		ListenPort:    48121,
		Hostnames:     []string{"192.0.2.10"},
		RemoteSession: sess,
	}); err != nil {
		t.Fatalf("expected remote session to access /api/next/library, got %+v", err)
	}

	req = WithRemoteListener(httptest.NewRequest(http.MethodPost, "http://192.0.2.10:48121/api/path/pick", nil))
	req.Host = "192.0.2.10:48121"
	req.Header.Set("Content-Type", "application/json")
	if err := GuardRequest(req, "/api/path/pick", GuardOptions{
		APIToken:      token,
		ListenPort:    48121,
		Hostnames:     []string{"192.0.2.10"},
		RemoteSession: sess,
	}); err == nil || err.Code != "remote_forbidden" {
		t.Fatalf("expected remote_forbidden on /api/path/pick, got %+v", err)
	}
}

func TestPersistentSessionStoreRateLimitStreamsAndFailClosed(t *testing.T) {
	dir := t.TempDir()
	storeFile := filepath.Join(dir, "remote-sessions.json")
	now := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }

	fp := PasswordFingerprint("hash-v1")
	store := NewSessionStore(SessionStoreOptions{
		StorePath:         func() string { return storeFile },
		Now:               clock,
		MaxAttempts:       2,
		MaxGlobalAttempts: 4,
		Window:            5 * time.Minute,
	})

	// 1. Create session -> persists atomically with 0600 perms.
	sess, cookieVal, err := store.CreateSession(fp, "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/605.1")
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	if sess.Device != "iPhone · Safari" {
		t.Fatalf("unexpected device summary %q", sess.Device)
	}
	if runtime.GOOS != "windows" {
		info, err := os.Stat(storeFile)
		if err != nil {
			t.Fatalf("stat sessions file: %v", err)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Fatalf("expected 0600 on sessions file, got %o", perm)
		}
	}

	// 2. Reload in a brand-new SessionStore instance and verify session survives restart.
	reloaded := NewSessionStore(SessionStoreOptions{
		StorePath: func() string { return storeFile },
		Now:       clock,
	})
	cookieHeader := RemoteSessionCookie + "=" + cookieVal
	got, ok := reloaded.AuthenticateCookieHeader(cookieHeader, fp)
	if !ok || got.ID != sess.ID {
		t.Fatalf("reloaded AuthenticateCookieHeader failed: ok=%v got=%+v", ok, got)
	}
	// Duplicate cookie header must be rejected.
	if _, ok := reloaded.AuthenticateCookieHeader(cookieHeader+"; "+cookieHeader, fp); ok {
		t.Fatal("duplicate wgse_session cookie must be rejected")
	}

	// 3. TrackStream cancels immediately on RevokeSession.
	var canceled atomic.Bool
	release, ok := reloaded.TrackStream(sess.ID, func() { canceled.Store(true) })
	if !ok {
		t.Fatal("TrackStream failed for active session")
	}
	defer release()
	if _, err := reloaded.RevokeSession(sess.ID); err != nil {
		t.Fatalf("RevokeSession: %v", err)
	}
	if !canceled.Load() {
		t.Fatal("TrackStream callback was not invoked on RevokeSession")
	}
	if _, ok := reloaded.AuthenticateCookieHeader(cookieHeader, fp); ok {
		t.Fatal("revoked session must not authenticate")
	}

	// 4. Rate limiting (per-IP lockout + in-flight reservation).
	fin1, _, allowed1 := store.ReserveLoginAttempt("192.0.2.50")
	fin2, _, allowed2 := store.ReserveLoginAttempt("192.0.2.50")
	if !allowed1 || !allowed2 {
		t.Fatal("first two login attempts should be allowed")
	}
	// Third concurrent in-flight attempt must be blocked immediately.
	if _, retryAfter, allowed3 := store.ReserveLoginAttempt("192.0.2.50"); allowed3 || retryAfter < 1 {
		t.Fatalf("expected 3rd concurrent attempt to be rate-limited, allowed=%v retry=%d", allowed3, retryAfter)
	}
	fin1(LoginFailed)
	fin2(LoginFailed)
	if _, retryAfter, allowed := store.ReserveLoginAttempt("192.0.2.50"); allowed || retryAfter <= 0 {
		t.Fatalf("expected IP lockout after 2 failures, allowed=%v retry=%d", allowed, retryAfter)
	}
	// Advance clock past window -> allowed again.
	now = now.Add(6 * time.Minute)
	fin3, _, allowedAfter := store.ReserveLoginAttempt("192.0.2.50")
	if !allowedAfter {
		t.Fatal("expected attempt to be allowed after rate-limit window elapsed")
	}
	fin3(LoginSucceeded)

	// 5. Fail-closed on corrupt/unreadable sessions store, recovered only by RevokeAll.
	corruptFile := filepath.Join(dir, "corrupt-sessions.json")
	if err := os.WriteFile(corruptFile, []byte("{not-an-array"), 0o600); err != nil {
		t.Fatalf("write corrupt file: %v", err)
	}
	corruptStore := NewSessionStore(SessionStoreOptions{
		StorePath: func() string { return corruptFile },
		Now:       clock,
	})
	if _, _, err := corruptStore.CreateSession(fp, "Chrome/130"); err == nil {
		t.Fatal("CreateSession must fail closed on corrupt sessions file")
	}
	if corruptStore.ActiveStoreReadError() == nil {
		t.Fatal("expected ActiveStoreReadError to be non-nil on corrupt sessions file")
	}
	// File must not have been overwritten by CreateSession.
	stillCorrupt, _ := os.ReadFile(corruptFile)
	if string(stillCorrupt) != "{not-an-array" {
		t.Fatalf("corrupt sessions file was unexpectedly overwritten: %q", stillCorrupt)
	}
	// RevokeAll replaces the unreadable store cleanly with [] and clears the read error.
	if err := corruptStore.RevokeAll(); err != nil {
		t.Fatalf("RevokeAll on corrupt store: %v", err)
	}
	if corruptStore.ActiveStoreReadError() != nil {
		t.Fatalf("expected read error cleared after RevokeAll, got %v", corruptStore.ActiveStoreReadError())
	}
	if _, _, err := corruptStore.CreateSession(fp, "Chrome/130"); err != nil {
		t.Fatalf("CreateSession after RevokeAll recovery failed: %v", err)
	}
}
