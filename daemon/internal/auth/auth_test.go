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
	"sync"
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
	t.Parallel()
	// Generated with Node.js crypto.scryptSync(N=32768, r=8, p=1, keylen=32) matching remote-access-config.ts.
	const nodeHash = "scrypt$ln=15,r=8,p=1$ASNFZ4mrze8BI0VniavN7w$qclfEeo3QY-d5eK-_h30FZWD3M-Z0hMki_QzOysyBo4"
	if !IsValidPasswordHash(nodeHash) {
		t.Fatal("IsValidPasswordHash rejected valid Node scrypt hash")
	}
	var validOK, wrongOK bool
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		validOK = VerifyRemotePassword("wgse-poc-password-2026", nodeHash)
	}()
	go func() {
		defer wg.Done()
		wrongOK = VerifyRemotePassword("wrong-password-2026", nodeHash)
	}()
	if VerifyRemotePassword("", nodeHash) {
		t.Fatal("VerifyRemotePassword accepted empty password")
	}
	if _, err := HashRemotePassword("short"); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected ErrInvalidPassword for short password, got %v", err)
	}
	if _, err := HashRemotePassword("bad\x00password"); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected ErrInvalidPassword for NUL byte, got %v", err)
	}
	wg.Wait()
	if !validOK {
		t.Fatal("VerifyRemotePassword failed on Node-generated scrypt hash")
	}
	if wrongOK {
		t.Fatal("VerifyRemotePassword accepted wrong password")
	}
}

func TestRemoteAccessConfigTOMLRoundTripAndPermissions(t *testing.T) {
	t.Parallel()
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

	// Ensure unrelated keys were preserved (both single- and double-quoted TOML strings are valid).
	raw, _ := os.ReadFile(cfgPath)
	if !strings.Contains(string(raw), `mygenomes_library = "/data/library"`) && !strings.Contains(string(raw), `mygenomes_library = '/data/library'`) {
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
	t.Parallel()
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
	fwdReq.AddCookie(BuildSessionCookie(cookieVal, true, false))
	fwdReq = WithLocalPort(fwdReq, desktopPort)

	if IsLocalDesktopRequest(fwdReq, desktopPort) || IsTrustedDesktopRequest(fwdReq, desktopPort) {
		t.Fatal("forwarded request must never be treated as local desktop")
	}
	if !HasRemoteSessionCookie(fwdReq, desktopPort) {
		t.Fatal("forwarded request with wgse_session cookie must set HasRemoteSessionCookie")
	}
}

func TestGuardRequestHostOriginCSRFAndContentType(t *testing.T) {
	t.Parallel()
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

func TestListSessionsCancelsStreamsOnReloadError(t *testing.T) {
	t.Parallel()
	for _, failure := range []string{"store", "marker"} {
		t.Run(failure, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "sessions.json")
			store := NewSessionStore(SessionStoreOptions{StorePath: func() string { return path }})
			fp := PasswordFingerprint("hash")
			sess, _, err := store.CreateSession(fp, "Browser", false)
			if err != nil {
				t.Fatal(err)
			}
			var canceled atomic.Bool
			release, _, ok := store.TrackStream(sess.ID, fp, func() { canceled.Store(true) })
			if !ok {
				t.Fatal("TrackStream failed")
			}
			defer release()
			if failure == "store" {
				err = os.WriteFile(path, []byte("{"), 0o600)
			} else {
				err = os.Mkdir(signOutAllMarkerPath(path), 0o700)
			}
			if err != nil {
				t.Fatal(err)
			}
			if len(store.ListSessions(fp)) != 0 || !canceled.Load() {
				t.Fatal("failed reload did not clear sessions and cancel active streams")
			}
		})
	}
}

func TestPersistentSessionStoreRateLimitStreamsAndFailClosed(t *testing.T) {
	t.Parallel()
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
	sess, cookieVal, err := store.CreateSession(fp, "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/605.1", false)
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
	got, ok := reloaded.AuthenticateCookieHeader(cookieHeader, fp, false)
	if !ok || got.ID != sess.ID {
		t.Fatalf("reloaded AuthenticateCookieHeader failed: ok=%v got=%+v", ok, got)
	}
	// Duplicate cookie header must be rejected.
	if _, ok := reloaded.AuthenticateCookieHeader(cookieHeader+"; "+cookieHeader, fp, false); ok {
		t.Fatal("duplicate wgse_session cookie must be rejected")
	}

	// 3. TrackStream cancels immediately on RevokeSession.
	var canceled atomic.Bool
	release, suppressed, ok := reloaded.TrackStream(sess.ID, fp, func() { canceled.Store(true) })
	if !ok || suppressed {
		t.Fatalf("TrackStream failed for active session: suppressed=%v ok=%v", suppressed, ok)
	}
	defer release()
	if _, err := reloaded.RevokeSession(sess.ID); err != nil {
		t.Fatalf("RevokeSession: %v", err)
	}
	if !canceled.Load() {
		t.Fatal("TrackStream callback was not invoked on RevokeSession")
	}
	if _, ok := reloaded.AuthenticateCookieHeader(cookieHeader, fp, false); ok {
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
	if _, _, err := corruptStore.CreateSession(fp, "Chrome/130", false); err == nil {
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
	if _, _, err := corruptStore.CreateSession(fp, "Chrome/130", false); err != nil {
		t.Fatalf("CreateSession after RevokeAll recovery failed: %v", err)
	}
}

func TestNonASCIIPasswordUTF16CodeUnitBoundaries(t *testing.T) {
	t.Parallel()
	// 4x "é" = 8 UTF-8 bytes, 4 UTF-16 code units -> too short (Node parity).
	if err := ValidateRemotePassword(strings.Repeat("é", 4)); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected password_too_short for 4x 'é', got %v", err)
	}
	// 3x "🔐" = 12 UTF-8 bytes, 6 UTF-16 code units -> too short.
	if err := ValidateRemotePassword(strings.Repeat("🔐", 3)); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected password_too_short for 3x emoji, got %v", err)
	}
	// 4x "🔐" = 16 UTF-8 bytes, 8 UTF-16 code units -> valid minimum.
	emojiMin := strings.Repeat("🔐", 4)
	if err := ValidateRemotePassword(emojiMin); err != nil {
		t.Fatalf("expected 4x emoji (8 UTF-16 units) valid, got %v", err)
	}
	// 200x "é" = 400 UTF-8 bytes, 200 UTF-16 code units -> valid in Node & Go, hashes & verifies!
	longNonASCII := strings.Repeat("é", 200)
	if err := ValidateRemotePassword(longNonASCII); err != nil {
		t.Fatalf("expected 200x 'é' (200 UTF-16 units) valid, got %v", err)
	}
	hash, err := HashRemotePassword(longNonASCII)
	if err != nil {
		t.Fatalf("HashRemotePassword(200x 'é'): %v", err)
	}
	var matchOK, mismatchOK bool
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		matchOK = VerifyRemotePassword(longNonASCII, hash)
	}()
	go func() {
		defer wg.Done()
		mismatchOK = VerifyRemotePassword(longNonASCII+"x", hash)
	}()
	// 256x "é" (256 UTF-16 units) accepted; 257x "é" (257 UTF-16 units) rejected.
	if err := ValidateRemotePassword(strings.Repeat("é", 256)); err != nil {
		t.Fatalf("expected 256x 'é' valid, got %v", err)
	}
	if err := ValidateRemotePassword(strings.Repeat("é", 257)); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected 257x 'é' rejected, got %v", err)
	}
	// 128x "🔐" (256 UTF-16 units) accepted; 129x "🔐" (258 UTF-16 units) rejected.
	if err := ValidateRemotePassword(strings.Repeat("🔐", 128)); err != nil {
		t.Fatalf("expected 128x emoji valid, got %v", err)
	}
	if err := ValidateRemotePassword(strings.Repeat("🔐", 129)); !errors.Is(err, ErrInvalidPassword) {
		t.Fatalf("expected 129x emoji rejected, got %v", err)
	}
	wg.Wait()
	if !matchOK {
		t.Fatal("VerifyRemotePassword rejected valid 200x 'é' password (>256 UTF-8 bytes, <=256 UTF-16 units)")
	}
	if mismatchOK {
		t.Fatal("VerifyRemotePassword accepted mismatched non-ASCII password")
	}
}

func TestRemoteAccessConfigTOMLPreservesArraysOfTablesSymlinksAndRejectsMalformed(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	realCfg := filepath.Join(dir, "real-config.toml")
	linkCfg := filepath.Join(dir, "config.toml")

	// Include [[plugins]] array-of-tables immediately after [remote_access].
	initial := strings.Join([]string{
		`mygenomes_library = "/data/library"`,
		``,
		`[server]`,
		`remote_port = 48155`,
		``,
		`[remote_access]`,
		`enabled = false`,
		``,
		`[[plugins]]`,
		`name = "alpha"`,
		`enabled = true`,
		``,
		`[[plugins]]`,
		`name = "beta"`,
		`enabled = false`,
		``,
	}, "\n")
	if err := os.WriteFile(realCfg, []byte(initial), 0o644); err != nil {
		t.Fatalf("write real config: %v", err)
	}
	if err := os.Symlink(realCfg, linkCfg); err != nil {
		t.Fatalf("symlink config: %v", err)
	}

	crypto := FastTestPasswordCrypto()
	hash, err := crypto.HashPassword("valid-toml-password")
	if err != nil {
		t.Fatalf("HashPassword: %v", err)
	}

	// Update through symlink: target is updated, symlink stays a symlink, and [[plugins]] is preserved.
	if err := WriteRemoteAccessConfig(linkCfg, true, hash); err != nil {
		t.Fatalf("WriteRemoteAccessConfig via symlink: %v", err)
	}
	linfo, err := os.Lstat(linkCfg)
	if err != nil {
		t.Fatalf("lstat symlink: %v", err)
	}
	if linfo.Mode()&os.ModeSymlink == 0 {
		t.Fatalf("WriteRemoteAccessConfig severed symlink %s", linkCfg)
	}
	rawAfter, err := os.ReadFile(realCfg)
	if err != nil {
		t.Fatalf("read real config: %v", err)
	}
	if !strings.Contains(string(rawAfter), "alpha") || !strings.Contains(string(rawAfter), "beta") {
		t.Fatalf("WriteRemoteAccessConfig dropped [[plugins]] array-of-tables:\n%s", rawAfter)
	}
	parsed, err := ReadRemoteAccessConfig(linkCfg)
	if err != nil {
		t.Fatalf("ReadRemoteAccessConfig: %v", err)
	}
	if !parsed.Enabled || parsed.PasswordHash != hash || parsed.RemotePort != 48155 {
		t.Fatalf("unexpected parsed config after update: %+v", parsed)
	}

	// Malformed TOML containing [remote_access] enabled=true MUST be rejected on read AND write.
	malformedPath := filepath.Join(dir, "malformed.toml")
	malformedContent := fmt.Sprintf("[remote_access]\nenabled = true\npassword_hash = %q\nbroken = [1, 2\n", hash)
	if err := os.WriteFile(malformedPath, []byte(malformedContent), 0o600); err != nil {
		t.Fatalf("write malformed: %v", err)
	}
	malCfg, err := ReadRemoteAccessConfig(malformedPath)
	if err == nil || malCfg.Enabled {
		t.Fatalf("expected error and Enabled=false for malformed TOML, got cfg=%+v err=%v", malCfg, err)
	}
	if err := WriteRemoteAccessConfig(malformedPath, false, ""); err == nil {
		t.Fatal("WriteRemoteAccessConfig must refuse to overwrite malformed TOML")
	}
	stillMalformed, _ := os.ReadFile(malformedPath)
	if string(stillMalformed) != malformedContent {
		t.Fatalf("malformed TOML was modified: %q", stillMalformed)
	}

	// Verify shared settings lock contends with active lock and reclaims dead-PID lock.
	lockTarget := filepath.Join(dir, "locked.toml")
	lockPath := filepath.Join(dir, ".locked.toml.lock")
	activeRec, err := newLockRecord()
	if err != nil {
		t.Fatalf("newLockRecord: %v", err)
	}
	heldLocksMu.Lock()
	heldLocks[activeRec] = struct{}{}
	heldLocksMu.Unlock()
	if err := os.WriteFile(lockPath, []byte(activeRec), 0o600); err != nil {
		t.Fatalf("write active lock: %v", err)
	}
	if err := WithSettingsFileLockTimeout(lockTarget, 60*time.Millisecond, func(string) error { return nil }); err == nil {
		t.Fatal("expected lock timeout while active lock is held")
	}
	// Release active record from heldLocks (simulating crashed/unreleased same-process lock -> reclaimable).
	heldLocksMu.Lock()
	delete(heldLocks, activeRec)
	heldLocksMu.Unlock()
	if err := WithSettingsFileLockTimeout(lockTarget, 500*time.Millisecond, func(string) error { return nil }); err != nil {
		t.Fatalf("expected abandoned lock to be reclaimed, got %v", err)
	}
}

func TestSessionStoreMultiInstanceRevocationAndDurability(t *testing.T) {
	dir := t.TempDir()
	storeFile := filepath.Join(dir, "remote-sessions.json")
	now := time.Date(2026, 12, 12, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	fp := PasswordFingerprint("hash-multi")

	storeA := NewSessionStore(SessionStoreOptions{StorePath: func() string { return storeFile }, Now: clock})
	storeB := NewSessionStore(SessionStoreOptions{StorePath: func() string { return storeFile }, Now: clock})

	sess1, cookie1, err := storeA.CreateSession(fp, "Chrome/130", false)
	if err != nil {
		t.Fatalf("storeA CreateSession 1: %v", err)
	}
	sess2, cookie2, err := storeA.CreateSession(fp, "Firefox/130", false)
	if err != nil {
		t.Fatalf("storeA CreateSession 2: %v", err)
	}

	// Store B authenticates session 1 (warms its cache).
	hdr1 := RemoteSessionCookie + "=" + cookie1
	hdr2 := RemoteSessionCookie + "=" + cookie2
	if got, ok := storeB.AuthenticateCookieHeader(hdr1, fp, false); !ok || got.ID != sess1.ID {
		t.Fatalf("storeB failed initial auth of sess1: ok=%v got=%+v", ok, got)
	}

	// Store A revokes session 1.
	if _, err := storeA.RevokeSession(sess1.ID); err != nil {
		t.Fatalf("storeA RevokeSession: %v", err)
	}

	// Store B MUST immediately reject session 1 and not list it!
	if _, ok := storeB.AuthenticateCookieHeader(hdr1, fp, false); ok {
		t.Fatal("storeB accepted session revoked by storeA")
	}
	for _, s := range storeB.ListSessions(fp) {
		if s.ID == sess1.ID {
			t.Fatalf("storeB still listed session revoked by storeA: %+v", s)
		}
	}

	// Store B creates session 3 and updates lastSeen on session 2 -> MUST NOT resurrect session 1!
	if _, _, err := storeB.CreateSession(fp, "Safari/18", false); err != nil {
		t.Fatalf("storeB CreateSession 3: %v", err)
	}
	now = now.Add(time.Minute)
	if _, ok := storeB.AuthenticateCookieHeader(hdr2, fp, false); !ok {
		t.Fatal("storeB failed auth on sess2")
	}
	if _, ok := storeA.AuthenticateCookieHeader(hdr1, fp, false); ok {
		t.Fatal("session 1 was resurrected on disk by storeB")
	}

	// Crash-durability: directory fsync failure must prevent clearing pending revocations
	// and must keep signOutAllNotDurable set on marker failure.
	origSync := syncDirectoryFn
	t.Cleanup(func() { syncDirectoryFn = origSync })

	syncDirectoryFn = func(string) error { return errors.New("simulated dir fsync failure") }
	if _, err := storeA.RevokeSession(sess2.ID); err == nil {
		t.Fatal("expected RevokeSession to fail when dir fsync fails")
	}
	if !storeA.HasPendingRevocations() {
		t.Fatal("expected HasPendingRevocations=true after dir fsync failure")
	}

	// Corrupt store + failing dir fsync during RevokeAll must leave HasSignOutAllNotDurable=true.
	corruptFile := filepath.Join(dir, "corrupt-durable.json")
	if err := os.WriteFile(corruptFile, []byte("not-json"), 0o600); err != nil {
		t.Fatalf("write corrupt file: %v", err)
	}
	durableStore := NewSessionStore(SessionStoreOptions{StorePath: func() string { return corruptFile }, Now: clock})
	if err := durableStore.RevokeAll(); err == nil {
		t.Fatal("expected RevokeAll to fail when dir fsync fails")
	}
	if !durableStore.HasSignOutAllNotDurable() {
		t.Fatal("expected HasSignOutAllNotDurable=true when marker dir fsync fails")
	}

	// Once dir fsync succeeds again, FlushPendingRevocations completes and clears flags.
	syncDirectoryFn = origSync
	if err := durableStore.FlushPendingRevocations(); err != nil {
		t.Fatalf("FlushPendingRevocations after fsync recovery: %v", err)
	}
	if durableStore.HasSignOutAllNotDurable() || durableStore.HasPendingRevocations() {
		t.Fatal("expected durable flags cleared after recovery flush")
	}
}

func TestMultiHeaderCookieParsingAndGuardNonLoopbackTokenRejection(t *testing.T) {
	t.Parallel()
	// Multi-header Cookie parsing (P2-1): cookie in second header is seen; split duplicate is rejected.
	const validVal = "0123456789abcdef0123456789abcdef.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
	req := httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48121/api/next/library", nil)
	req.Header.Add("Cookie", "theme=dark")
	req.Header.Add("Cookie", RemoteSessionCookie+"="+validVal)
	if !HasSessionCookie(CookieHeaderValue(req), false) {
		t.Fatal("HasSessionCookie missed wgse_session in second Cookie header field")
	}
	id, _, ok := ParseSessionCookie(CookieHeaderValue(req), false)
	if !ok || id != "0123456789abcdef0123456789abcdef" {
		t.Fatalf("ParseSessionCookie failed on multi-header Cookie: ok=%v id=%q", ok, id)
	}

	// Two wgse_session cookies split across two Cookie header fields -> rejected as duplicate.
	dupReq := httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48121/api/next/library", nil)
	dupReq.Header.Add("Cookie", RemoteSessionCookie+"="+validVal)
	dupReq.Header.Add("Cookie", RemoteSessionCookie+"="+validVal)
	if _, _, ok := ParseSessionCookie(CookieHeaderValue(dupReq), false); ok {
		t.Fatal("ParseSessionCookie must reject duplicate wgse_session across multiple Cookie headers")
	}

	// P1-1: GuardRequest rejects desktop token from non-loopback peer on wildcard primary listener.
	token := strings.Repeat("t", 32)
	nonLoopback := httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48120/api/next/library", nil)
	nonLoopback.Host = "192.0.2.10:48120"
	nonLoopback.RemoteAddr = "192.0.2.55:54321"
	nonLoopback.Header.Set(APITokenHeader, token)
	err := GuardRequest(nonLoopback, "/api/next/library", GuardOptions{
		APIToken:   token,
		ListenPort: 48120,
		Hostnames:  []string{"192.0.2.10"},
	})
	if err == nil || err.Status != http.StatusUnauthorized || err.Code != "unauthorized" {
		t.Fatalf("expected 401 unauthorized for non-loopback desktop token, got %+v", err)
	}
}

func TestSessionTransportBindingOnLogout(t *testing.T) {
	for _, persistent := range []bool{false, true} {
		t.Run(fmt.Sprintf("persistent=%t", persistent), func(t *testing.T) {
			var opts SessionStoreOptions
			if persistent {
				path := filepath.Join(t.TempDir(), "sessions.json")
				opts.StorePath = func() string { return path }
			}
			s := NewSessionStore(opts)
			defer s.Close()
			fp := PasswordFingerprint("password")
			_, value, err := s.CreateSession(fp, "browser", true)
			if err != nil {
				t.Fatal(err)
			}
			wrong := BuildSessionCookie(value, false, false).Name + "=" + value
			if _, ok := s.AuthenticateCookieHeader(wrong, fp, false); ok {
				t.Fatal("HTTP authenticated an HTTPS session")
			}
			if err := s.RevokeFromCookieHeader(wrong, fp, false); err != nil {
				t.Fatal(err)
			}
			cookie := BuildSessionCookie(value, true, false)
			header := cookie.Name + "=" + value
			if _, ok := s.AuthenticateCookieHeader(header, fp, true); !ok {
				t.Fatal("HTTP logout revoked an HTTPS session")
			}
			if err := s.RevokeFromCookieHeader(header, fp, true); err != nil {
				t.Fatal(err)
			}
			if _, ok := s.AuthenticateCookieHeader(header, fp, true); ok {
				t.Fatal("HTTPS logout left the session active")
			}
			clear := BuildSessionCookie("", true, true)
			if clear.Name != cookie.Name || !clear.Secure || clear.MaxAge >= 0 {
				t.Fatal("logout did not clear the Secure cookie")
			}
		})
	}
}

func TestSessionReloadPrunesUntrackedTimestamps(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sessions.json")
	store := NewSessionStore(SessionStoreOptions{StorePath: func() string { return path }})
	sess, _, err := store.CreateSession(PasswordFingerprint("hash-v1"), "browser", false)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("[]"), 0o600); err != nil {
		t.Fatal(err)
	}
	store.ListSessions(PasswordFingerprint("hash-v1"))
	if _, exists := store.lastPersistedSeen[sess.ID]; exists {
		t.Fatal("removed session timestamp retained")
	}
}

func TestSessionOrderingWithinSecond(t *testing.T) {
	for _, persistent := range []bool{false, true} {
		t.Run(fmt.Sprint(persistent), func(t *testing.T) {
			path := ""
			if persistent {
				path = filepath.Join(t.TempDir(), "sessions.json")
			}
			now := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
			store := NewSessionStore(SessionStoreOptions{StorePath: func() string { return path }, Now: func() time.Time { return now }})
			older, _, err := store.CreateSession(PasswordFingerprint("hash-v1"), "older", false)
			if err != nil {
				t.Fatal(err)
			}
			now = now.Add(time.Millisecond)
			newer, _, err := store.CreateSession(PasswordFingerprint("hash-v1"), "newer", false)
			if err != nil {
				t.Fatal(err)
			}
			listed := store.ListSessions(PasswordFingerprint("hash-v1"))
			if len(listed) != 2 || listed[0].ID != newer.ID {
				t.Errorf("sessions not newest first: %+v", listed)
			}
			now = now.Add(time.Millisecond)
			for i := 2; i <= maxActiveSessions; i++ {
				if _, _, err := store.CreateSession(PasswordFingerprint("hash-v1"), "additional", false); err != nil {
					t.Fatal(err)
				}
			}
			for _, item := range store.ListSessions(PasswordFingerprint("hash-v1")) {
				if item.ID == older.ID {
					t.Error("evicted newer session before older one")
				}
			}
		})
	}
}

func TestSessionDelayedLastSeenDoesNotMoveBackwards(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sessions.json")
	store := NewSessionStore(SessionStoreOptions{StorePath: func() string { return path }})
	sess, _, err := store.CreateSession(PasswordFingerprint("hash-v1"), "browser", false)
	if err != nil {
		t.Fatal(err)
	}
	later := time.Now().UTC().Add(time.Second)
	store.persistLastSeen(path, sess.ID, later)
	other := NewSessionStore(SessionStoreOptions{StorePath: func() string { return path }})
	other.persistLastSeen(path, sess.ID, later.Add(-time.Millisecond))
	listed := store.ListSessions(PasswordFingerprint("hash-v1"))
	if len(listed) != 1 || listed[0].LastSeenAt != later.Format(time.RFC3339Nano) {
		t.Fatalf("last seen moved backwards: %+v", listed)
	}
}

func TestM28ReclaimsAbsentClients(t *testing.T) {
	now := time.Unix(10000, 0)
	store := NewSessionStore(SessionStoreOptions{Now: func() time.Time { return now }})
	finish, _, ok := store.ReserveLoginAttempt("old")
	if !ok {
		t.Fatal("first attempt rejected")
	}
	finish(LoginFailed)
	now = now.Add(24 * time.Hour)
	finish, _, ok = store.ReserveLoginAttempt("new")
	if !ok {
		t.Fatal("new attempt rejected")
	}
	finish(LoginSucceeded)
	if len(store.failedByClient) != 0 {
		t.Fatalf("expired client histories retained: %v", store.failedByClient)
	}
}
