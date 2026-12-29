package server

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

var (
	testDesktopToken  = strings.Repeat("t", 32)
	testUpstreamToken = strings.Repeat("u", 32)
)

func fastTestPasswordCrypto() auth.PasswordCrypto {
	hashFn := func(password string) (string, error) {
		if err := auth.ValidateRemotePassword(password); err != nil {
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
	return auth.PasswordCrypto{
		Hash: hashFn,
		Verify: func(password, storedHash string) bool {
			expected, err := hashFn(password)
			return err == nil && expected == storedHash
		},
	}
}

func setupUIFixtures(t *testing.T) (nextDir, classicWebDir, classicDistDir string) {
	t.Helper()
	nextDir = t.TempDir()
	nextHTML := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body><div id=app>Next SPA</div></body></html>`
	if err := os.WriteFile(filepath.Join(nextDir, "index.html"), []byte(nextHTML), 0o644); err != nil {
		t.Fatalf("write next index.html: %v", err)
	}
	assets := filepath.Join(nextDir, "assets")
	if err := os.MkdirAll(assets, 0o755); err != nil {
		t.Fatalf("mkdir next assets: %v", err)
	}
	if err := os.WriteFile(filepath.Join(assets, "bundle.js"), []byte("export const ok = true;"), 0o644); err != nil {
		t.Fatalf("write bundle.js: %v", err)
	}

	classicWebDir = t.TempDir()
	classicHTML := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body><div id=app>Classic UI</div></body></html>`
	if err := os.WriteFile(filepath.Join(classicWebDir, "index.html"), []byte(classicHTML), 0o644); err != nil {
		t.Fatalf("write classic index.html: %v", err)
	}
	if err := os.WriteFile(filepath.Join(classicWebDir, "styles.css"), []byte("body { color: black; }"), 0o644); err != nil {
		t.Fatalf("write styles.css: %v", err)
	}

	classicDistDir = t.TempDir()
	clientDir := filepath.Join(classicDistDir, "web", "src", "client")
	if err := os.MkdirAll(clientDir, 0o755); err != nil {
		t.Fatalf("mkdir classic client: %v", err)
	}
	if err := os.WriteFile(filepath.Join(clientDir, "app.js"), []byte("console.log('classic');"), 0o644); err != nil {
		t.Fatalf("write app.js: %v", err)
	}
	return nextDir, classicWebDir, classicDistDir
}

func startDesktopTestServer(t *testing.T, srv *Server) (*httptest.Server, int) {
	t.Helper()
	ts := httptest.NewServer(srv.Handler())
	checkWorkspaceDrainedAtCleanup(t, srv)
	t.Cleanup(ts.Close)
	port := ts.Listener.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(port)
	return ts, port
}

func doJSON(t *testing.T, client *http.Client, method, rawURL string, body any, headers map[string]string) (*http.Response, map[string]any) {
	t.Helper()
	var bodyReader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			t.Fatalf("marshal body: %v", err)
		}
		bodyReader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, rawURL, bodyReader)
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		if strings.EqualFold(k, "Host") {
			req.Host = v
		} else {
			req.Header.Set(k, v)
		}
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("%s %s failed: %v", method, rawURL, err)
	}
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	var parsed map[string]any
	_ = json.Unmarshal(raw, &parsed)
	return resp, parsed
}

func TestStaticAssetsClassicAndNextConfinementCSPAndTokenInjection(t *testing.T) {
	t.Parallel()
	nextDir, classicWebDir, classicDistDir := setupUIFixtures(t)

	outsideFile := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outsideFile, []byte("secret"), 0o600); err != nil {
		t.Fatalf("write outside: %v", err)
	}
	if err := os.Symlink(outsideFile, filepath.Join(nextDir, "leak.txt")); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlinks unavailable: %v", err)
		}
		t.Fatal(err)
	}

	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NextDistDir:      nextDir,
		ClassicWebDir:    classicWebDir,
		ClassicDistDir:   classicDistDir,
		ConfigFilePath:   filepath.Join(t.TempDir(), "config.toml"),
		SessionsFilePath: filepath.Join(t.TempDir(), "sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}

	// 1. Desktop GET /next/ serves HTML with desktop token, CSP, and Cache-Control: no-store.
	resp, err := client.Get(ts.URL + "/next/")
	if err != nil {
		t.Fatalf("GET /next/: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /next/ status = %d", resp.StatusCode)
	}
	if !strings.Contains(string(body), `<meta name="gfc-api-token" content="`+testDesktopToken+`">`) {
		t.Fatalf("desktop /next/ missing API token injection: %s", body)
	}
	if resp.Header.Get("Content-Security-Policy") != auth.ContentSecurityPolicy {
		t.Fatalf("unexpected CSP header: %q", resp.Header.Get("Content-Security-Policy"))
	}
	if resp.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("expected Cache-Control: no-store on index HTML, got %q", resp.Header.Get("Cache-Control"))
	}

	// 2. Desktop GET /next/ carrying a port-shared wgse_session cookie MUST still receive desktop token (#2647).
	reqWithCookie, _ := http.NewRequest(http.MethodGet, ts.URL+"/next/", nil)
	reqWithCookie.AddCookie(&http.Cookie{
		Name:  auth.RemoteSessionCookie,
		Value: "0123456789abcdef0123456789abcdef.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
	})
	resp, err = client.Do(reqWithCookie)
	if err != nil {
		t.Fatalf("GET /next/ with cookie: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), testDesktopToken) {
		t.Fatalf("desktop /next/ with port-shared wgse_session cookie lost desktop token (#2647): %d %s", resp.StatusCode, body)
	}

	// 3. /next/assets/bundle.js serves with Cache-Control: no-cache and JS content-type.
	resp, err = client.Get(ts.URL + "/next/assets/bundle.js")
	if err != nil {
		t.Fatalf("GET /next/assets/bundle.js: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("Cache-Control") != "no-cache" || !strings.Contains(string(body), "export const ok") {
		t.Fatalf("unexpected /next/assets/bundle.js response: status=%d cc=%q body=%q", resp.StatusCode, resp.Header.Get("Cache-Control"), body)
	}

	// 4. SPA deep route falls back to index.html.
	resp, err = client.Get(ts.URL + "/next/library/person-1")
	if err != nil {
		t.Fatalf("GET /next/library/person-1: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "Next SPA") {
		t.Fatalf("expected SPA fallback, got %d %q", resp.StatusCode, body)
	}

	// 5. Classic UI routes work on desktop loopback.
	for _, tc := range []struct {
		path    string
		wantSub string
	}{
		{"/classic/", "Classic UI"},
		{"/styles.css", "color: black"},
		{"/client/app.js", "console.log('classic')"},
	} {
		resp, err := client.Get(ts.URL + tc.path)
		if err != nil {
			t.Fatalf("GET %s: %v", tc.path, err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(b), tc.wantSub) {
			t.Fatalf("GET %s failed: status=%d body=%q", tc.path, resp.StatusCode, b)
		}
	}

	// 6. Symlink escape inside /next/ is blocked (404).
	resp, err = client.Get(ts.URL + "/next/leak.txt")
	if err != nil {
		t.Fatalf("GET /next/leak.txt: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 on symlink escape, got %d", resp.StatusCode)
	}

	// 7. Enable remote access and verify remote listener NEVER receives desktop token or Classic UI.
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "remote-assets-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable remote access failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", remotePort)

	resp, err = client.Get(remoteBase + "/next/")
	if err != nil {
		t.Fatalf("remote GET /next/: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /next/ status = %d", resp.StatusCode)
	}
	if strings.Contains(string(body), testDesktopToken) {
		t.Fatalf("remote /next/ MUST NEVER contain desktop API token: %s", body)
	}
	if !strings.Contains(string(body), `<meta name="wgse-remote-access" content="1">`) {
		t.Fatalf("remote /next/ missing remote access meta tag: %s", body)
	}

	// Classic UI must be refused on the remote listener with 403 desktop_only.
	resp, data := doJSON(t, client, http.MethodGet, remoteBase+"/classic/", nil, nil)
	if resp.StatusCode != http.StatusForbidden || data["code"] != "desktop_only" {
		t.Fatalf("expected 403 desktop_only for remote /classic/, got %d %+v", resp.StatusCode, data)
	}
}

func TestDualListenerRemoteLoginDesktopLogoutRevocationAndSSEClosure2647(t *testing.T) {
	t.Parallel()
	// Authenticated upstream mock requiring daemon-held Bearer token, serving /v1/library and /v1/jobs/qc1/events (SSE).
	var upstreamCanceled atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"code":"unauthorized"}}`))
			return
		}
		switch r.URL.Path {
		case "/v1/library":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"entries":[]}`))
		case "/v1/jobs/qc1/events":
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			flusher := w.(http.Flusher)
			_, _ = fmt.Fprint(w, "data: {\"event\":\"started\"}\n\n")
			flusher.Flush()
			<-r.Context().Done()
			upstreamCanceled.Add(1)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	tmpDir := t.TempDir()
	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		UpstreamURL:      upURL,
		UpstreamToken:    testUpstreamToken,
		ConfigFilePath:   filepath.Join(tmpDir, "config.toml"),
		SessionsFilePath: filepath.Join(tmpDir, "remote-sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
		DiscoverAddresses: func(extra []string) (DiscoveredRemoteAddresses, error) {
			return BuildRemoteAddresses(AddressDiscoveryInput{
				IPs:               []netip.Addr{netip.MustParseAddr("192.0.2.10")},
				HostName:          "example.test",
				ExtraAllowedHosts: extra,
			}), nil
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, desktopPort := startDesktopTestServer(t, srv)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// Enable remote access from desktop loopback.
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "desktop-logout-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	if remotePort <= 0 || remotePort == desktopPort {
		t.Fatalf("unexpected remotePort=%d desktopPort=%d", remotePort, desktopPort)
	}
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", remotePort)

	signInRemote := func() *http.Cookie {
		resp, data := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
			map[string]any{"password": "desktop-logout-pw"},
			map[string]string{"Origin": remoteBase},
		)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("remote login failed: %d %+v", resp.StatusCode, data)
		}
		cookies := resp.Cookies()
		if len(cookies) != 1 || cookies[0].Name != auth.RemoteSessionCookie || !cookies[0].HttpOnly || cookies[0].SameSite != http.SameSiteStrictMode {
			t.Fatalf("unexpected set-cookie: %+v", cookies)
		}
		return cookies[0]
	}

	openRemoteSSE := func(cookie *http.Cookie) (*http.Response, chan error) {
		sseClient := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
		req, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/jobs/qc1/events", nil)
		req.AddCookie(cookie)
		resp, err := sseClient.Do(req)
		if err != nil {
			t.Fatalf("open remote SSE: %v", err)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("remote SSE status = %d", resp.StatusCode)
		}
		br := bufio.NewReader(resp.Body)
		line, err := br.ReadString('\n')
		if err != nil || !strings.Contains(line, `"started"`) {
			resp.Body.Close()
			t.Fatalf("failed reading initial SSE line: err=%v line=%q", err, line)
		}
		closedCh := make(chan error, 1)
		go func() {
			_, rerr := io.Copy(io.Discard, br)
			resp.Body.Close()
			closedCh <- rerr
		}()
		return resp, closedCh
	}

	// Scenario 1: Public desktop-port logout (cookie only, no X-GFC-Token) revokes session and closes remote SSE stream.
	cookieA := signInRemote()
	cookieHeaderA := cookieA.Name + "=" + cookieA.Value

	// Remote listener accepts the session on /api/next/library.
	if resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": cookieHeaderA}); resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on remote /api/next/library, got %d", resp.StatusCode)
	}
	// Desktop port MUST NOT authorize /api/next/library via wgse_session cookie (#2647).
	if resp, _ := doJSON(t, client, http.MethodGet, ts.URL+"/api/next/library", nil, map[string]string{"Cookie": cookieHeaderA}); resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 on desktop /api/next/library with cookie only, got %d", resp.StatusCode)
	}

	_, sseClosedA := openRemoteSSE(cookieA)

	logoutRespA, _ := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/logout",
		map[string]any{},
		map[string]string{"Cookie": cookieHeaderA, "Origin": ts.URL},
	)
	if logoutRespA.StatusCode != http.StatusOK {
		t.Fatalf("desktop-port public logout failed: %d", logoutRespA.StatusCode)
	}
	if setCookie := logoutRespA.Header.Get("Set-Cookie"); !strings.Contains(setCookie, "wgse_session=;") || !strings.Contains(setCookie, "Max-Age=0") {
		t.Fatalf("expected cookie clear header, got %q", setCookie)
	}

	select {
	case <-sseClosedA:
	case <-time.After(2 * time.Second):
		t.Fatal("remote SSE stream did not close after desktop-port public logout (#2647)")
	}

	// Original cookie is now rejected on remote listener.
	if resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": cookieHeaderA}); resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 after desktop-port logout, got %d", resp.StatusCode)
	}
	// Remote status reports authenticated=false.
	if resp, data := doJSON(t, client, http.MethodGet, remoteBase+"/api/remote-access/status", nil, map[string]string{"Cookie": cookieHeaderA}); resp.StatusCode != http.StatusOK || data["authenticated"] != false {
		t.Fatalf("expected remote status authenticated=false, got %d %+v", resp.StatusCode, data)
	}

	// Scenario 2: Desktop-token logout (with X-GFC-Token + port-shared wgse_session cookie) ALSO revokes session and closes remote SSE stream.
	cookieB := signInRemote()
	cookieHeaderB := cookieB.Name + "=" + cookieB.Value
	_, sseClosedB := openRemoteSSE(cookieB)

	logoutRespB, _ := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/logout",
		map[string]any{},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Cookie": cookieHeaderB, "Origin": ts.URL},
	)
	if logoutRespB.StatusCode != http.StatusOK {
		t.Fatalf("desktop-token logout failed: %d", logoutRespB.StatusCode)
	}
	select {
	case <-sseClosedB:
	case <-time.After(2 * time.Second):
		t.Fatal("remote SSE stream did not close after desktop-token logout (#2647)")
	}
	if resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": cookieHeaderB}); resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 after desktop-token logout, got %d", resp.StatusCode)
	}

	// Desktop status shows 0 active sessions.
	statusResp, statusData := doJSON(t, client, http.MethodGet, ts.URL+"/api/remote-access/status", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if statusResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop status failed: %d", statusResp.StatusCode)
	}
	sessionsList, _ := statusData["sessions"].([]any)
	if len(sessionsList) != 0 {
		t.Fatalf("expected 0 sessions after logout, got %+v", sessionsList)
	}

	// Scenario 3: change_password revokes active sessions and closes open SSE streams immediately.
	cookieC := signInRemote()
	cookieHeaderC := cookieC.Name + "=" + cookieC.Value
	_, sseClosedC := openRemoteSSE(cookieC)

	chgResp, chgData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "change_password", "password": "rotated-secret-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL},
	)
	if chgResp.StatusCode != http.StatusOK || chgData["enabled"] != true {
		t.Fatalf("change_password failed: %d %+v", chgResp.StatusCode, chgData)
	}
	select {
	case <-sseClosedC:
	case <-time.After(2 * time.Second):
		t.Fatal("remote SSE stream did not close after change_password")
	}
	if resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": cookieHeaderC}); resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for old session after change_password, got %d", resp.StatusCode)
	}
	if resp, data := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "desktop-logout-pw"},
		map[string]string{"Origin": remoteBase},
	); resp.StatusCode != http.StatusUnauthorized || data["code"] != "invalid_password" {
		t.Fatalf("expected old password rejected after rotation, got %d %+v", resp.StatusCode, data)
	}
	if resp, data := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "rotated-secret-pw"},
		map[string]string{"Origin": remoteBase},
	); resp.StatusCode != http.StatusOK || data["authenticated"] != true {
		t.Fatalf("expected new password accepted after rotation, got %d %+v", resp.StatusCode, data)
	}

	// Verify CSRF Origin check, Content-Type enforcement, and desktop-token rejection on remote listener.
	if resp, data := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "rotated-secret-pw"},
		map[string]string{"Origin": "http://evil.example"},
	); resp.StatusCode != http.StatusForbidden || data["code"] != "bad_origin" {
		t.Fatalf("expected 403 bad_origin on cross-origin login, got %d %+v", resp.StatusCode, data)
	}
	badCTReq, _ := http.NewRequest(http.MethodPost, remoteBase+"/api/remote-access/login", strings.NewReader(`{"password":"rotated-secret-pw"}`))
	badCTReq.Header.Set("Content-Type", "text/plain")
	badCTReq.Header.Set("Origin", remoteBase)
	badCTResp, err := client.Do(badCTReq)
	if err != nil {
		t.Fatalf("bad content-type request: %v", err)
	}
	badCTResp.Body.Close()
	if badCTResp.StatusCode != http.StatusUnsupportedMediaType {
		t.Fatalf("expected 415 for text/plain POST, got %d", badCTResp.StatusCode)
	}
	if resp, data := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{auth.APITokenHeader: testDesktopToken}); resp.StatusCode != http.StatusUnauthorized || data["code"] != "unauthorized" {
		t.Fatalf("desktop X-GFC-Token must be rejected on remote listener, got %d %+v", resp.StatusCode, data)
	}

	// Verify scoped Host allow-list: remote listener accepts 192.0.2.10:<remotePort>, desktop listener rejects 192.0.2.10:<desktopPort>.
	if resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/remote-access/status", nil, map[string]string{"Host": fmt.Sprintf("192.0.2.10:%d", remotePort)}); resp.StatusCode != http.StatusOK {
		t.Fatalf("remote listener rejected discovered Host 192.0.2.10:%d with %d", remotePort, resp.StatusCode)
	}
	if resp, data := doJSON(t, client, http.MethodGet, remoteBase+"/api/remote-access/status", nil, map[string]string{"Host": fmt.Sprintf("evil.example:%d", remotePort)}); resp.StatusCode != http.StatusForbidden || data["code"] != "bad_host" {
		t.Fatalf("remote listener should reject evil.example with bad_host, got %d %+v", resp.StatusCode, data)
	}
	if resp, data := doJSON(t, client, http.MethodGet, ts.URL+"/api/remote-access/status", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"Host":              fmt.Sprintf("192.0.2.10:%d", desktopPort),
	}); resp.StatusCode != http.StatusForbidden || data["code"] != "bad_host" {
		t.Fatalf("desktop loopback listener MUST reject remote-only Host 192.0.2.10:%d, got %d %+v", desktopPort, resp.StatusCode, data)
	}

	// Disable remote access cleanly stops the remote listener.
	disableResp, disableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "disable"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if disableResp.StatusCode != http.StatusOK || disableData["remoteListening"] != false {
		t.Fatalf("disable failed: %d %+v", disableResp.StatusCode, disableData)
	}
	// Dialing the old remote port should now fail.
	if conn, dialErr := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", remotePort), 250*time.Millisecond); dialErr == nil {
		conn.Close()
		t.Fatalf("expected remote port %d to be closed after disable", remotePort)
	}

	// All three upstream SSE handlers should have observed context cancellation promptly.
	deadline := time.Now().Add(time.Second)
	for upstreamCanceled.Load() < 3 && time.Now().Before(deadline) {
		time.Sleep(2 * time.Millisecond)
	}
	if got := upstreamCanceled.Load(); got < 3 {
		t.Fatalf("expected >=3 canceled upstream SSE handlers, got %d", got)
	}
}

func TestRemotePortConflictRollsBackConfig(t *testing.T) {
	t.Parallel()
	tmpDir := t.TempDir()
	cfgPath := filepath.Join(tmpDir, "config.toml")
	fastCrypto := fastTestPasswordCrypto()

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		ConfigFilePath:   cfgPath,
		SessionsFilePath: filepath.Join(tmpDir, "sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, desktopPort := startDesktopTestServer(t, srv)
	// Configure remote_port equal to desktopPort so enabling conflicts and rolls back.
	if err := os.WriteFile(cfgPath, []byte(fmt.Sprintf("[server]\nremote_port = %d\n", desktopPort)), 0o600); err != nil {
		t.Fatalf("write config.toml: %v", err)
	}

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	resp, data := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "conflict-test-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if resp.StatusCode != http.StatusConflict || data["code"] != "remote_port_conflict" {
		t.Fatalf("expected 409 remote_port_conflict, got %d %+v", resp.StatusCode, data)
	}

	// config.toml must have been rolled back to disabled.
	cfg, err := auth.ReadRemoteAccessConfig(cfgPath)
	if err != nil {
		t.Fatalf("ReadRemoteAccessConfig: %v", err)
	}
	if cfg.Enabled {
		t.Fatalf("expected config.toml rolled back to enabled=false, got %+v", cfg)
	}
}

func TestRemoteAccessRateLimitAndCorruptStoreFailClosed(t *testing.T) {
	t.Parallel()
	tmpDir := t.TempDir()
	sessionsPath := filepath.Join(tmpDir, "remote-sessions.json")
	fastCrypto := fastTestPasswordCrypto()
	hash, err := fastCrypto.HashPassword("valid-secret-pw")
	if err != nil {
		t.Fatalf("HashPassword: %v", err)
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: hash,
		SessionsFilePath:   sessionsPath,
		RemoteBindHosts:    []string{"127.0.0.1"},
		PasswordCrypto:     &fastCrypto,
		SessionStoreOptions: &auth.SessionStoreOptions{
			MaxAttempts:       2,
			MaxGlobalAttempts: 10,
			Window:            5 * time.Minute,
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// 2 wrong passwords -> 401; 3rd attempt -> 429 rate_limited + Retry-After.
	for i := 0; i < 2; i++ {
		resp, data := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/login",
			map[string]any{"password": "wrong-password"},
			map[string]string{"Origin": ts.URL},
		)
		if resp.StatusCode != http.StatusUnauthorized || data["code"] != "invalid_password" {
			t.Fatalf("attempt %d: expected 401 invalid_password, got %d %+v", i, resp.StatusCode, data)
		}
	}
	resp, data := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/login",
		map[string]any{"password": "valid-secret-pw"},
		map[string]string{"Origin": ts.URL},
	)
	if resp.StatusCode != http.StatusTooManyRequests || data["code"] != "rate_limited" || resp.Header.Get("Retry-After") == "" {
		t.Fatalf("expected 429 rate_limited with Retry-After, got %d %+v retry=%q", resp.StatusCode, data, resp.Header.Get("Retry-After"))
	}

	// Corrupt sessions store fails closed on login, then recovers via desktop revoke-all.
	if err := os.WriteFile(sessionsPath, []byte("corrupt-not-json"), 0o600); err != nil {
		t.Fatalf("write corrupt sessions file: %v", err)
	}
	srv2, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: hash,
		SessionsFilePath:   sessionsPath,
		RemoteBindHosts:    []string{"127.0.0.1"},
		PasswordCrypto:     &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New srv2: %v", err)
	}
	defer srv2.Close()
	ts2, _ := startDesktopTestServer(t, srv2)

	resp, data = doJSON(t, client, http.MethodPost, ts2.URL+"/api/remote-access/login",
		map[string]any{"password": "valid-secret-pw"},
		map[string]string{"Origin": ts2.URL},
	)
	if resp.StatusCode != http.StatusInternalServerError || data["code"] != "remote_session_store_unreadable" {
		t.Fatalf("expected 500 remote_session_store_unreadable, got %d %+v", resp.StatusCode, data)
	}

	// Desktop Sign out all recovers the unreadable store cleanly.
	resp, data = doJSON(t, client, http.MethodPost, ts2.URL+"/api/remote-access/sessions/revoke",
		map[string]any{"all": true},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if resp.StatusCode != http.StatusOK || data["sessionsUnreadable"] != false {
		t.Fatalf("expected revoke-all recovery, got %d %+v", resp.StatusCode, data)
	}
	resp, data = doJSON(t, client, http.MethodPost, ts2.URL+"/api/remote-access/login",
		map[string]any{"password": "valid-secret-pw"},
		map[string]string{"Origin": ts2.URL},
	)
	if resp.StatusCode != http.StatusOK || data["authenticated"] != true {
		t.Fatalf("expected login to succeed after recovery, got %d %+v", resp.StatusCode, data)
	}
}

func TestNativePickerEndpointIntegration(t *testing.T) {
	t.Parallel()
	pickedPath := filepath.Join(t.TempDir(), "sample.cram")
	mockPicker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/pick" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get(auth.APITokenHeader) != testDesktopToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"path":      pickedPath,
			"kind":      r.URL.Query().Get("kind"),
			"cancelled": false,
		})
	}))
	defer mockPicker.Close()

	pickerPort := mockPicker.Listener.Addr().(*net.TCPAddr).Port
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativePickerPort: pickerPort,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{}

	// Unauthenticated request -> 401
	resp, _ := doJSON(t, client, http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "file"}, nil)
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token, got %d", resp.StatusCode)
	}

	// Authenticated request -> forwards to Tauri native picker.
	resp, payload := doJSON(t, client, http.MethodPost, ts.URL+"/api/path/pick",
		map[string]any{"kind": "file", "title": "Choose BAM/CRAM"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if resp.StatusCode != http.StatusOK || payload["path"] != pickedPath || payload["cancelled"] != false {
		t.Fatalf("unexpected picker response: %d %+v", resp.StatusCode, payload)
	}
}

func Test2810NativePickerDirectoryNewRootIncludesCanonicalPath(t *testing.T) {
	t.Parallel()
	baseDir := t.TempDir()
	realDir := filepath.Join(baseDir, "real-folder")
	if err := os.MkdirAll(realDir, 0o755); err != nil {
		t.Fatal(err)
	}
	wantCanon, err := filepath.EvalSymlinks(realDir)
	if err != nil {
		t.Fatal(err)
	}
	pickedDir := realDir
	linkDir := filepath.Join(baseDir, "link-folder")
	if err := os.Symlink(realDir, linkDir); err == nil {
		pickedDir = linkDir
	}

	var cancelled atomic.Bool
	mockPicker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/pick" || r.Header.Get(auth.APITokenHeader) != testDesktopToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if cancelled.Load() {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"kind":      r.URL.Query().Get("kind"),
				"cancelled": true,
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"path":      pickedDir,
			"kind":      r.URL.Query().Get("kind"),
			"cancelled": false,
		})
	}))
	defer mockPicker.Close()

	pickerPort := mockPicker.Listener.Addr().(*net.TCPAddr).Port
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativePickerPort: pickerPort,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{}
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	for _, kind := range []string{"directory", "folder"} {
		resp, payload := doJSON(t, client, http.MethodPost, ts.URL+"/api/path/pick",
			map[string]any{"kind": kind, "newRoot": true},
			headers,
		)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("kind=%s: expected 200, got %d %+v", kind, resp.StatusCode, payload)
		}
		if payload["path"] != pickedDir {
			t.Fatalf("kind=%s: expected path=%q, got %+v", kind, pickedDir, payload)
		}
		if payload["canonicalPath"] != wantCanon {
			t.Fatalf("kind=%s: expected canonicalPath=%q, got %+v", kind, wantCanon, payload)
		}
	}

	// Without newRoot, canonicalPath is not added.
	resp, payload := doJSON(t, client, http.MethodPost, ts.URL+"/api/path/pick",
		map[string]any{"kind": "directory"},
		headers,
	)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", resp.StatusCode)
	}
	if _, has := payload["canonicalPath"]; has {
		t.Fatalf("did not expect canonicalPath without newRoot: %+v", payload)
	}

	// Cancelled native pick does not add canonicalPath.
	cancelled.Store(true)
	resp, payload = doJSON(t, client, http.MethodPost, ts.URL+"/api/path/pick",
		map[string]any{"kind": "directory", "newRoot": true},
		headers,
	)
	if resp.StatusCode != http.StatusOK || payload["cancelled"] != true {
		t.Fatalf("expected cancelled 200, got %d %+v", resp.StatusCode, payload)
	}
	if _, has := payload["canonicalPath"]; has {
		t.Fatalf("did not expect canonicalPath on cancelled pick: %+v", payload)
	}
}

func TestV1ProxyKeepAliveLockFreeSSEAndClientDisconnectCleanup(t *testing.T) {
	t.Parallel()
	var upstreamConns atomic.Int64
	sseReady := make(chan struct{})
	sseRelease := make(chan struct{})
	disconnectCanceled := make(chan struct{}, 1)

	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"code":"unauthorized"}}`))
			return
		}
		switch r.URL.Path {
		case "/v1/jobs/job-1/events":
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			flusher := w.(http.Flusher)
			_, _ = fmt.Fprint(w, "data: {\"event\":\"started\"}\n\n")
			flusher.Flush()
			close(sseReady)
			select {
			case <-sseRelease:
				_, _ = fmt.Fprint(w, "data: {\"event\":\"done\"}\n\n")
				flusher.Flush()
			case <-r.Context().Done():
			}
		case "/v1/jobs/disconnect-test/events":
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			flusher := w.(http.Flusher)
			_, _ = fmt.Fprint(w, "data: {\"event\":\"live\"}\n\n")
			flusher.Flush()
			<-r.Context().Done()
			disconnectCanceled <- struct{}{}
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = fmt.Fprint(w, `{"ok":true}`)
		}
	}))
	upstream.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			upstreamConns.Add(1)
		}
	}
	upstream.Start()
	defer upstream.Close()

	upURL, _ := url.Parse(upstream.URL)
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: testUpstreamToken,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)

	// 1. Verify HTTP/1.1 keep-alive connection reuse on repeated /v1/ops calls.
	for i := 0; i < 2; i++ {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/ops", nil)
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /v1/ops #%d: %v", i, err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("unexpected /v1/ops status %d", resp.StatusCode)
		}
	}
	if conns := upstreamConns.Load(); conns != 1 {
		t.Fatalf("expected 1 pooled keep-alive upstream connection for 2 requests, got %d", conns)
	}

	// 2. Verify SSE streams immediately AND does NOT hold workspaceMu (#2648).
	sseReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/job-1/events", nil)
	sseReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	sseResp, err := http.DefaultClient.Do(sseReq)
	if err != nil {
		t.Fatalf("GET SSE: %v", err)
	}
	defer sseResp.Body.Close()

	reader := bufio.NewReader(sseResp.Body)
	firstLine, err := reader.ReadString('\n')
	if err != nil || !strings.Contains(firstLine, `"started"`) {
		t.Fatalf("unexpected first SSE line: err=%v line=%q", err, firstLine)
	}
	<-sseReady

	doneUpdate := make(chan uint64, 1)
	go func() {
		gen, uerr := srv.UpdateWorkspace(upURL, testUpstreamToken, false)
		if uerr != nil {
			t.Errorf("UpdateWorkspace: %v", uerr)
		}
		doneUpdate <- gen
	}()
	select {
	case gen := <-doneUpdate:
		if gen != 2 {
			t.Fatalf("expected workspace generation 2, got %d", gen)
		}
	case <-time.After(500 * time.Millisecond):
		t.Fatal("UpdateWorkspace blocked while SSE stream was open (#2648 regression)")
	}

	close(sseRelease)
	var secondLine string
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read second SSE line: %v", err)
		}
		if strings.HasPrefix(line, "data:") {
			secondLine = line
			break
		}
	}
	if !strings.Contains(secondLine, `"done"`) {
		t.Fatalf("unexpected second SSE line: %q", secondLine)
	}

	// 3. Verify client disconnect mid-SSE immediately cancels upstream request (no leaked goroutines).
	discCtx, discCancel := context.WithCancel(context.Background())
	discReq, _ := http.NewRequestWithContext(discCtx, http.MethodGet, ts.URL+"/v1/jobs/disconnect-test/events", nil)
	discReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	discClient := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	discResp, err := discClient.Do(discReq)
	if err != nil {
		t.Fatalf("GET disconnect SSE: %v", err)
	}
	discReader := bufio.NewReader(discResp.Body)
	if line, err := discReader.ReadString('\n'); err != nil || !strings.Contains(line, `"live"`) {
		discResp.Body.Close()
		t.Fatalf("unexpected live SSE line: err=%v line=%q", err, line)
	}
	// Disconnect client.
	discCancel()
	_ = discResp.Body.Close()

	select {
	case <-disconnectCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("upstream SSE handler did not receive context cancellation after client disconnect")
	}
}

func TestBuildRemoteAddressesPrioritizationAndFiltering(t *testing.T) {
	t.Parallel()
	disc := BuildRemoteAddresses(AddressDiscoveryInput{
		IPs: []netip.Addr{
			netip.MustParseAddr("127.0.0.1"),
			netip.MustParseAddr("169.254.1.2"),
			netip.MustParseAddr("fe80::1"),
			netip.MustParseAddr("192.0.2.25"),
			netip.MustParseAddr("100.64.0.42"),
		},
		HostName:          "example.test",
		TailscaleDNSNames: []string{"node.example.test."},
		ExtraAllowedHosts: []string{"custom.example.test", "*.wildcard.bad"},
	})

	if len(disc.Targets) < 3 {
		t.Fatalf("expected prioritized targets, got %+v", disc.Targets)
	}
	if disc.Targets[0].Kind != "tailscale" || disc.Targets[0].Host != "node.example.test" {
		t.Fatalf("expected tailscale DNS target first, got %+v", disc.Targets[0])
	}
	if disc.Targets[1].Kind != "tailscale" || disc.Targets[1].Host != "100.64.0.42" {
		t.Fatalf("expected tailscale IPv4 second, got %+v", disc.Targets[1])
	}
	if disc.Targets[2].Kind != "lan" || disc.Targets[2].Host != "192.0.2.25" {
		t.Fatalf("expected LAN IPv4 third, got %+v", disc.Targets[2])
	}

	hostSet := make(map[string]bool)
	for _, h := range disc.Hostnames {
		hostSet[h] = true
	}
	for _, want := range []string{"node.example.test", "100.64.0.42", "192.0.2.25", "example.test", "custom.example.test"} {
		if !hostSet[want] {
			t.Fatalf("expected %q in allowed hostnames: %+v", want, disc.Hostnames)
		}
	}
	for _, reject := range []string{"127.0.0.1", "169.254.1.2", "[fe80::1]", "*.wildcard.bad"} {
		if hostSet[reject] {
			t.Fatalf("did not expect %q in allowed hostnames: %+v", reject, disc.Hostnames)
		}
	}
}

func TestUpstreamProxyIdentityHeaderAllowlistOfflinePolicyAndURLValidation(t *testing.T) {
	t.Parallel()
	// P0-2: Upstream URL validation on New and UpdateWorkspace.
	for _, bad := range []string{
		"http://localhost:8000",
		"http://192.0.2.10:8000",
		"http://user:pass@127.0.0.1:8000",
		"http://127.0.0.1:8000?k=v",
		"http://127.0.0.1:8000#frag",
		"http://127.0.0.1:8000/prefix",
		"ftp://127.0.0.1:8000",
	} {
		u, err := url.Parse(bad)
		if err != nil {
			t.Fatalf("parse %q: %v", bad, err)
		}
		if _, err := New(Config{APIToken: testDesktopToken, UpstreamURL: u, UpstreamToken: testUpstreamToken}); err == nil {
			t.Fatalf("New accepted invalid upstream URL %q", bad)
		}
	}
	validLoopback, _ := url.Parse("http://127.0.0.1:8000")
	if _, err := New(Config{APIToken: testDesktopToken, UpstreamURL: validLoopback}); err == nil {
		t.Fatal("New accepted UpstreamURL without UpstreamToken")
	}

	type capturedReq struct {
		Method  string
		Path    string
		Query   string
		Headers http.Header
		Body    string
	}
	var (
		mu             sync.Mutex
		captured       []capturedReq
		inFlightOps    atomic.Int32
		maxInFlightOps atomic.Int32
		opsEntered     = make(chan struct{}, 2)
		opsRelease     = make(chan struct{})
	)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"code":"unauthorized"}}`))
			return
		}
		bodyBytes, _ := io.ReadAll(r.Body)
		mu.Lock()
		captured = append(captured, capturedReq{
			Method:  r.Method,
			Path:    r.URL.Path,
			Query:   r.URL.RawQuery,
			Headers: r.Header.Clone(),
			Body:    string(bodyBytes),
		})
		mu.Unlock()

		// Always emit forbidden response headers to verify the proxy strips them.
		w.Header().Set("Set-Cookie", "evil=1")
		w.Header().Set("Access-Control-Allow-Origin", "*")

		if r.URL.Path == "/v1/ops/qc/slow" || r.URL.Path == "/v1/library/suggest" {
			cur := inFlightOps.Add(1)
			for {
				prev := maxInFlightOps.Load()
				if cur <= prev || maxInFlightOps.CompareAndSwap(prev, cur) {
					break
				}
			}
			opsEntered <- struct{}{}
			<-opsRelease
			inFlightOps.Add(-1)
		}
		if r.URL.Path == "/v1/system" {
			// Emit a 302 redirect to verify proxy rejects redirects as 502.
			w.Header().Set("Location", "http://evil.example/")
			w.WriteHeader(http.StatusFound)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	tmpDir := t.TempDir()
	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		UpstreamURL:      upURL,
		UpstreamToken:    testUpstreamToken,
		ConfigFilePath:   filepath.Join(tmpDir, "config.toml"),
		SessionsFilePath: filepath.Join(tmpDir, "sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	// UpdateWorkspace must also reject non-loopback URLs and missing tokens without mutating state.
	badHost, _ := url.Parse("http://localhost:9999")
	if _, err := srv.UpdateWorkspace(badHost, testUpstreamToken, false); err == nil {
		t.Fatal("UpdateWorkspace accepted localhost upstream URL")
	}
	if _, err := srv.UpdateWorkspace(upURL, "", false); err == nil {
		t.Fatal("UpdateWorkspace accepted empty upstream token")
	}

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// Enable remote access and sign in on remote listener.
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "proxy-boundary-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", int(enableData["remotePort"].(float64)))
	loginResp, _ := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "proxy-boundary-pw"},
		map[string]string{"Origin": remoteBase},
	)
	remoteCookie := loginResp.Cookies()[0]
	remoteCookieHdr := remoteCookie.Name + "=" + remoteCookie.Value

	// 1. Remote client sends spoofed Authorization, Origin, X-WGSE-Job-Inputs/Invocation, and ?full=1.
	resp, _ := doJSON(t, client, http.MethodGet, remoteBase+"/api/next/jobs/job1?full=1", nil, map[string]string{
		"Cookie":                remoteCookieHdr,
		"Authorization":         "Bearer client-spoofed",
		"Origin":                remoteBase,
		"X-WGSE-Job-Inputs":     "1",
		"X-WGSE-Job-Invocation": "1",
		"X-Custom-Spoof":        "evil",
	})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /api/next/jobs/job1 status = %d", resp.StatusCode)
	}
	if resp.Header.Get("Set-Cookie") != "" || resp.Header.Get("Access-Control-Allow-Origin") != "" {
		t.Fatalf("proxy leaked unsafe upstream response headers: %+v", resp.Header)
	}
	mu.Lock()
	last := captured[len(captured)-1]
	mu.Unlock()
	if last.Path != "/v1/jobs/job1" || last.Query != "" {
		t.Fatalf("remote /api/next/jobs/job1 forwarded unexpected path/query: %s?%s", last.Path, last.Query)
	}
	if last.Headers.Get("Authorization") != "Bearer "+testUpstreamToken {
		t.Fatalf("missing daemon bearer on upstream: %q", last.Headers.Get("Authorization"))
	}
	for _, forbidden := range []string{"X-WGSE-Job-Inputs", "X-WGSE-Job-Invocation", "Origin", "Cookie", "X-Custom-Spoof", "X-Forwarded-For", auth.APITokenHeader} {
		if got := last.Headers.Get(forbidden); got != "" {
			t.Fatalf("remote request leaked header %s=%q to upstream", forbidden, got)
		}
	}

	// 2. Desktop client calling /api/next/jobs/job1?full=1 gets daemon-derived desktop headers, NOT ?full=1 or spoofed headers.
	resp, _ = doJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job1?full=1", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"Authorization":     "Bearer client-spoofed",
		"X-Custom-Spoof":    "evil",
	})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("desktop GET /api/next/jobs/job1 status = %d", resp.StatusCode)
	}
	mu.Lock()
	last = captured[len(captured)-1]
	mu.Unlock()
	if last.Query != "" {
		t.Fatalf("desktop /api/next/jobs/job1 must strip ?full=1, got query=%q", last.Query)
	}
	if last.Headers.Get("X-WGSE-Job-Inputs") != "1" || last.Headers.Get("X-WGSE-Job-Invocation") != "1" {
		t.Fatalf("desktop /api/next/jobs/job1 missing derived desktop headers: %+v", last.Headers)
	}
	if last.Headers.Get("X-Custom-Spoof") != "" || last.Headers.Get(auth.APITokenHeader) != "" {
		t.Fatalf("desktop request leaked client headers: %+v", last.Headers)
	}

	// 3. Unknown /api/next/jobs sub-routes MUST return 404 without hitting upstream.
	mu.Lock()
	beforeCount := len(captured)
	mu.Unlock()
	for _, unknown := range []string{
		"/api/next/jobs/job1/unknown",
		"/api/next/jobs/job1/outputs/bad-receipt/reveal",
		"/api/next/unknown",
	} {
		r, _ := doJSON(t, client, http.MethodGet, ts.URL+unknown, nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if r.StatusCode != http.StatusNotFound {
			t.Fatalf("expected 404 for unknown route %s, got %d", unknown, r.StatusCode)
		}
	}

	// 4. P0-3: Disallowed /v1 routes (including /v1/downloads, /v1/openapi.json, /v1/health, and disabled /v1/viewer-file) MUST return 404 before hitting upstream.
	for _, tc := range []struct {
		method string
		path   string
		body   any
	}{
		{http.MethodPost, "/v1/downloads", map[string]any{"url": "https://example.invalid"}},
		{http.MethodGet, "/v1/viewer-file", nil},
		{http.MethodGet, "/v1/openapi.json", nil},
		{http.MethodGet, "/v1/health", nil},
	} {
		r, _ := doJSON(t, client, tc.method, ts.URL+tc.path, tc.body, map[string]string{auth.APITokenHeader: testDesktopToken})
		if r.StatusCode != http.StatusNotFound {
			t.Fatalf("expected 404 for disallowed desktop route %s %s, got %d", tc.method, tc.path, r.StatusCode)
		}
	}
	mu.Lock()
	afterCount := len(captured)
	mu.Unlock()
	if afterCount != beforeCount {
		t.Fatalf("disallowed routes reached upstream (%d unexpected calls)", afterCount-beforeCount)
	}

	// 5. P0-3: Offline enforcement on POST /v1/ops/* and POST /v1/estimate, plus lossless >53-bit integer preservation.
	rawOpBody := `{"input":"sample.bam","network":"on","bigInt":9007199254740993}`
	opReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/ops/qc/bam", strings.NewReader(rawOpBody))
	opReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	opReq.Header.Set("Content-Type", "application/json")
	opReq.Header.Set("X-WGSE-Job-ID", "job-123")
	opReq.Header.Set("X-WGSE-Job-Inputs", "1") // must NOT be forwarded from client on POST /v1/ops
	opResp, err := client.Do(opReq)
	if err != nil {
		t.Fatalf("POST /v1/ops/qc/bam: %v", err)
	}
	_, _ = io.Copy(io.Discard, opResp.Body)
	opResp.Body.Close()
	if opResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/ops/qc/bam status = %d", opResp.StatusCode)
	}
	mu.Lock()
	last = captured[len(captured)-1]
	mu.Unlock()
	if !strings.Contains(last.Body, `"network":"off"`) || !strings.Contains(last.Body, `9007199254740993`) {
		t.Fatalf("expected network=off and lossless bigInt in forwarded body, got: %s", last.Body)
	}
	if last.Headers.Get("X-WGSE-Job-ID") != "job-123" || last.Headers.Get("X-WGSE-Job-Inputs") != "" {
		t.Fatalf("unexpected headers on POST /v1/ops/qc/bam: %+v", last.Headers)
	}

	estResp, _ := doJSON(t, client, http.MethodPost, ts.URL+"/v1/estimate?extra=bad&caller_checks=1",
		map[string]any{"op": "qc/bam", "params": map[string]any{"network": "on"}},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if estResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/estimate status = %d", estResp.StatusCode)
	}
	mu.Lock()
	last = captured[len(captured)-1]
	mu.Unlock()
	if last.Query != "check_dependencies=1&caller_checks=1" {
		t.Fatalf("expected rewritten estimate query, got %q", last.Query)
	}
	if !strings.Contains(last.Body, `"network":"off"`) {
		t.Fatalf("expected params.network=off on /v1/estimate, got: %s", last.Body)
	}

	// Upstream 302 redirect is rejected with 502 Bad Gateway.
	redirResp, _ := doJSON(t, client, http.MethodGet, ts.URL+"/v1/system", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if redirResp.StatusCode != http.StatusBadGateway {
		t.Fatalf("expected 502 on upstream 302 redirect, got %d", redirResp.StatusCode)
	}

	// 6. Comparison requests must share job admission, despite having no job
	// summary for restart's idle check. Hold a delivered comparison first, then
	// retain the concurrent operation serialization check.
	var wg sync.WaitGroup
	heldDone := make(chan struct{}, 2)
	releaseOps := sync.OnceFunc(func() { close(opsRelease) })
	defer releaseOps()
	postHeld := func(path string) {
		defer wg.Done()
		defer func() { heldDone <- struct{}{} }()
		r, _ := doJSON(t, client, http.MethodPost, ts.URL+path,
			map[string]any{"input": "a.bam"},
			map[string]string{auth.APITokenHeader: testDesktopToken},
		)
		if r.StatusCode != http.StatusOK {
			t.Errorf("gated POST status = %d", r.StatusCode)
		}
	}
	wg.Add(1)
	go postHeld("/v1/library/suggest")
	select {
	case <-opsEntered:
	case <-heldDone:
		t.Fatal("held comparison ended before upstream")
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for held comparison")
	}
	ws := acquireTestWorkspace(t, srv).mustSnapshot()
	select {
	case ws.admissionGate <- struct{}{}:
		<-ws.admissionGate
		releaseOps()
		wg.Wait()
		t.Fatal("restart admission gate is free during proxied library comparison")
	default:
	}
	wg.Add(1)
	go postHeld("/v1/ops/qc/slow")
	time.Sleep(40 * time.Millisecond)
	if got := maxInFlightOps.Load(); got != 1 {
		releaseOps()
		wg.Wait()
		t.Fatalf("expected admission gate max in-flight=1, got %d", got)
	}
	releaseOps()
	wg.Wait()
	if got := maxInFlightOps.Load(); got != 1 {
		t.Fatalf("expected admission gate max in-flight=1 after completion, got %d", got)
	}
}

func TestWildcardPrimaryListenerRejectsNonLoopbackDesktopToken(t *testing.T) {
	t.Parallel()
	var upstreamHits atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamHits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"entries":[]}`))
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("wildcard-secret-pw")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      testUpstreamToken,
		WildcardHost:       true,
		ListenPort:         48120,
		ExtraHostnames:     []string{"192.0.2.10"},
		RemotePasswordHash: hash,
		PasswordCrypto:     &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	// Send directly to the primary listener handler from a non-loopback peer carrying valid X-GFC-Token.
	for _, target := range []string{"/api/next/library", "/v1/ops"} {
		req := httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48120"+target, nil)
		req.Host = "192.0.2.10:48120"
		req.RemoteAddr = "192.0.2.55:54321"
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		req = auth.WithLocalPort(req, 48120)

		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("wildcard primary listener accepted non-loopback desktop token on %s: status=%d body=%s", target, rec.Code, rec.Body.String())
		}
	}
	if upstreamHits.Load() != 0 {
		t.Fatalf("non-loopback desktop token reached upstream (%d hits)", upstreamHits.Load())
	}
}

func TestOpenSSEStreamClosesOnSessionExpiry(t *testing.T) {
	t.Parallel()
	tmpDir := t.TempDir()

	upstreamCanceled := make(chan struct{}, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		flusher := w.(http.Flusher)
		_, _ = fmt.Fprint(w, "data: {\"event\":\"open\"}\n\n")
		flusher.Flush()
		<-r.Context().Done()
		upstreamCanceled <- struct{}{}
	}))
	t.Cleanup(upstream.Close)
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		UpstreamURL:      upURL,
		UpstreamToken:    testUpstreamToken,
		ConfigFilePath:   filepath.Join(tmpDir, "config.toml"),
		SessionsFilePath: filepath.Join(tmpDir, "sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
		SessionStoreOptions: &auth.SessionStoreOptions{
			SessionLifetime: 150 * time.Millisecond,
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "expiry-sse-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", int(enableData["remotePort"].(float64)))
	loginResp, _ := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "expiry-sse-pw"},
		map[string]string{"Origin": remoteBase},
	)
	cookie := loginResp.Cookies()[0]

	req, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/jobs/exp1/events", nil)
	req.AddCookie(cookie)
	sseResp, err := client.Do(req)
	if err != nil {
		t.Fatalf("open SSE: %v", err)
	}
	defer sseResp.Body.Close()

	br := bufio.NewReader(sseResp.Body)
	line, err := br.ReadString('\n')
	if err != nil || !strings.Contains(line, `"open"`) {
		t.Fatalf("unexpected initial SSE line: err=%v line=%q", err, line)
	}

	closedCh := make(chan struct{}, 1)
	go func() {
		_, _ = io.Copy(io.Discard, br)
		closedCh <- struct{}{}
	}()

	// Without sending any new request, the open SSE stream MUST close once the 150ms session expires!
	select {
	case <-closedCh:
	case <-time.After(2 * time.Second):
		t.Fatal("open SSE stream outlived its expired remote session")
	}
	select {
	case <-upstreamCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("upstream SSE handler was not canceled when session expired")
	}
}

func TestStreamRegistrationOverlappingSuppressionOnPrimaryListener(t *testing.T) {
	t.Parallel()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"entries":[]}`))
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("suppress-race-pw")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      testUpstreamToken,
		WildcardHost:       true,
		ListenPort:         48120,
		ExtraHostnames:     []string{"192.0.2.10"},
		RemotePasswordHash: hash,
		PasswordCrypto:     &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	fp := auth.PasswordFingerprint(hash)
	sess, cookieVal, err := srv.sessions.CreateSession(fp, "Chrome/130", false)
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}

	// Simulate rollback setting suppression while an existing stream is registered and another tries to register.
	var existingCanceled atomic.Bool
	rel, wasSuppressed, ok := srv.sessions.TrackStream(sess.ID, fp, func() { existingCanceled.Store(true) })
	if !ok || wasSuppressed {
		t.Fatalf("initial TrackStream failed: suppressed=%v ok=%v", wasSuppressed, ok)
	}
	defer rel()

	// Rollback suppression atomically cancels existing streams AND blocks new registrations.
	srv.sessions.SetSuppressed(true)
	if !existingCanceled.Load() {
		t.Fatal("SetSuppressed(true) did not cancel existing stream")
	}
	if _, wasSuppressed, ok := srv.sessions.TrackStream(sess.ID, fp, func() {}); ok || !wasSuppressed {
		t.Fatalf("TrackStream after SetSuppressed(true) must report suppressed=true, ok=false; got suppressed=%v ok=%v", wasSuppressed, ok)
	}

	// Primary listener non-loopback request carrying the valid session cookie MUST receive 403 remote_access_suppressed.
	req := httptest.NewRequest(http.MethodGet, "http://192.0.2.10:48120/api/next/library", nil)
	req.Host = "192.0.2.10:48120"
	req.RemoteAddr = "192.0.2.55:54321"
	req.Header.Set("Cookie", auth.RemoteSessionCookie+"="+cookieVal)
	req = auth.WithLocalPort(req, 48120)

	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "remote_access_suppressed") {
		t.Fatalf("expected 403 remote_access_suppressed on primary listener, got %d %s", rec.Code, rec.Body.String())
	}
}

func TestLogoutRevokesSessionAfterStoreRecoveryAndMultiHeaderCookie(t *testing.T) {
	t.Parallel()
	tmpDir := t.TempDir()
	sessionsPath := filepath.Join(tmpDir, "sessions.json")
	cfgPath := filepath.Join(tmpDir, "config.toml")
	fastCrypto := fastTestPasswordCrypto()

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		ConfigFilePath:   cfgPath,
		SessionsFilePath: sessionsPath,
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "logout-recover-pw"},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", remotePort)

	// Sign in to create a persisted session.
	loginResp, _ := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "logout-recover-pw"},
		map[string]string{"Origin": remoteBase},
	)
	cookie := loginResp.Cookies()[0]
	savedSessions, err := os.ReadFile(sessionsPath)
	if err != nil {
		t.Fatalf("read saved sessions: %v", err)
	}

	// P1-3: Simulate remote logout where serveHTTP did NOT authenticate remoteSession (info.remoteSession == nil,
	// e.g. because the store was unreadable during serveHTTP and recovered before handleRemoteLogout ran).
	// Also split Cookie across multiple header fields (P2-1)!
	cfg, err := auth.ReadRemoteAccessConfig(cfgPath)
	if err != nil {
		t.Fatalf("ReadRemoteAccessConfig: %v", err)
	}
	logoutReq := httptest.NewRequest(http.MethodPost, remoteBase+"/api/remote-access/logout", strings.NewReader("{}"))
	logoutReq.Host = fmt.Sprintf("127.0.0.1:%d", remotePort)
	logoutReq.Header.Set("Content-Type", "application/json")
	logoutReq.Header.Add("Cookie", "other=value")
	logoutReq.Header.Add("Cookie", cookie.Name+"="+cookie.Value)
	logoutReq = auth.WithLocalPort(auth.WithRemoteListener(logoutReq), remotePort)

	rec := httptest.NewRecorder()
	srv.handleRemoteLogout(rec, logoutReq, requestAuthInfo{
		desktopAuthenticated: false,
		remoteSession:        nil, // simulates store unreadable during serveHTTP, now recovered on disk!
		config:               cfg,
		listenPort:           remotePort,
		isRemoteListener:     true,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on recovered logout, got %d %s", rec.Code, rec.Body.String())
	}
	// Persisted session MUST be revoked on disk!
	if _, ok := srv.sessions.AuthenticateCookieHeader(cookie.Name+"="+cookie.Value, auth.PasswordFingerprint(cfg.PasswordHash), false); ok {
		t.Fatal("logout returned 200 without revoking recovered session on disk")
	}

	// Restore session, corrupt the store, and verify logout fails closed (500) rather than reporting 200!
	if err := os.WriteFile(sessionsPath, []byte("corrupt-json"), 0o600); err != nil {
		t.Fatalf("corrupt sessions file: %v", err)
	}
	recCorrupt := httptest.NewRecorder()
	logoutReq2 := httptest.NewRequest(http.MethodPost, remoteBase+"/api/remote-access/logout", strings.NewReader("{}"))
	logoutReq2.Host = fmt.Sprintf("127.0.0.1:%d", remotePort)
	logoutReq2.Header.Set("Content-Type", "application/json")
	logoutReq2.Header.Add("Cookie", "other=value")
	logoutReq2.Header.Add("Cookie", cookie.Name+"="+cookie.Value)
	logoutReq2 = auth.WithLocalPort(auth.WithRemoteListener(logoutReq2), remotePort)
	srv.Handler().ServeHTTP(recCorrupt, logoutReq2)
	if recCorrupt.Code != http.StatusInternalServerError {
		t.Fatalf("expected 500 on logout with unreadable store, got %d %s", recCorrupt.Code, recCorrupt.Body.String())
	}

	// Restore valid sessions file and verify multi-header Cookie authenticates on remote /status!
	if err := os.WriteFile(sessionsPath, savedSessions, 0o600); err != nil {
		t.Fatalf("restore sessions file: %v", err)
	}
	statusReq := httptest.NewRequest(http.MethodGet, remoteBase+"/api/remote-access/status", nil)
	statusReq.Host = fmt.Sprintf("127.0.0.1:%d", remotePort)
	statusReq.Header.Add("Cookie", "other=value")
	statusReq.Header.Add("Cookie", cookie.Name+"="+cookie.Value)
	statusReq = auth.WithLocalPort(auth.WithRemoteListener(statusReq), remotePort)
	recStatus := httptest.NewRecorder()
	srv.Handler().ServeHTTP(recStatus, statusReq)
	if recStatus.Code != http.StatusOK || !strings.Contains(recStatus.Body.String(), `"authenticated":true`) {
		t.Fatalf("multi-header Cookie failed to authenticate on /status: %d %s", recStatus.Code, recStatus.Body.String())
	}
}

func TestLoginSlowBodyReleasesLimiterAndUpstreamHeaderTimeout(t *testing.T) {
	t.Parallel()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch r.URL.Path {
		case "/v1/ops":
			// Stall before writing response headers longer than UpstreamResponseHeaderTimeout.
			select {
			case <-time.After(500 * time.Millisecond):
			case <-r.Context().Done():
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true}`))
		case "/v1/jobs/slow-sse/events":
			// Write headers immediately, then wait 2x ResponseHeaderTimeout before emitting data.
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			flusher := w.(http.Flusher)
			flusher.Flush()
			select {
			case <-time.After(220 * time.Millisecond):
				_, _ = fmt.Fprint(w, "data: {\"event\":\"delayed\"}\n\n")
				flusher.Flush()
			case <-r.Context().Done():
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("slow-body-test-pw")
	srv, err := New(Config{
		APIToken:                      testDesktopToken,
		UpstreamURL:                   upURL,
		UpstreamToken:                 testUpstreamToken,
		RemotePasswordHash:            hash,
		PasswordCrypto:                &fastCrypto,
		LoginBodyReadTimeout:          100 * time.Millisecond,
		UpstreamResponseHeaderTimeout: 90 * time.Millisecond,
		SessionStoreOptions: &auth.SessionStoreOptions{
			MaxAttempts:       1, // only 1 concurrent/in-flight slot!
			MaxGlobalAttempts: 5,
			Window:            5 * time.Minute,
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, port := startDesktopTestServer(t, srv)

	// 1. Slow-body client sends headers with Content-Length: 100 and stalls sending the body.
	// With MaxAttempts=1 and LoginBodyReadTimeout=100ms, the server MUST time out (408) and release the slot!
	conn, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), time.Second)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	rawReq := fmt.Sprintf(
		"POST /api/remote-access/login HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: http://127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"password\":",
		port, port,
	)
	if _, err := conn.Write([]byte(rawReq)); err != nil {
		t.Fatalf("write slow headers: %v", err)
	}
	_ = conn.SetReadDeadline(time.Now().Add(2 * time.Second))
	statusLine, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil {
		t.Fatalf("expected 408 timeout response on stalled login body, read err=%v", err)
	}
	if !strings.Contains(statusLine, "408 Request Timeout") {
		t.Fatalf("expected 408 Request Timeout, got: %q", statusLine)
	}
	_ = conn.Close()

	// The rate-limit slot MUST have been released cleanly so a legitimate login immediately succeeds!
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	loginResp, loginData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/login",
		map[string]any{"password": "slow-body-test-pw"},
		map[string]string{"Origin": ts.URL},
	)
	if loginResp.StatusCode != http.StatusOK || loginData["authenticated"] != true {
		t.Fatalf("expected login to succeed after stalled body released reservation, got %d %+v", loginResp.StatusCode, loginData)
	}

	// 2. Finite UpstreamResponseHeaderTimeout aborts hung upstream headers with 502.
	hungResp, _ := doJSON(t, client, http.MethodGet, ts.URL+"/v1/ops", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if hungResp.StatusCode != http.StatusBadGateway {
		t.Fatalf("expected 502 when upstream headers stall past ResponseHeaderTimeout, got %d", hungResp.StatusCode)
	}

	// 3. Finite ResponseHeaderTimeout does NOT cut off an SSE stream after headers arrive!
	sseReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/slow-sse/events", nil)
	sseReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	sseResp, err := client.Do(sseReq)
	if err != nil {
		t.Fatalf("GET slow-sse: %v", err)
	}
	sseBody, _ := io.ReadAll(sseResp.Body)
	sseResp.Body.Close()
	if sseResp.StatusCode != http.StatusOK || !strings.Contains(string(sseBody), `"delayed"`) {
		t.Fatalf("SSE stream was cut off by ResponseHeaderTimeout: status=%d body=%q", sseResp.StatusCode, sseBody)
	}
}

func TestServerCloseCancelsDesktopStreamRetainedAcrossWorkspaceSwitch(t *testing.T) {
	t.Parallel()
	sseStarted := make(chan struct{}, 1)
	upstreamCanceled := make(chan struct{}, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		flusher := w.(http.Flusher)
		_, _ = fmt.Fprint(w, "data: {\"event\":\"gen1\"}\n\n")
		flusher.Flush()
		sseStarted <- struct{}{}
		<-r.Context().Done()
		upstreamCanceled <- struct{}{}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: testUpstreamToken,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ts, _ := startDesktopTestServer(t, srv)

	// Open desktop SSE stream on workspace generation 1.
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/retained1/events", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("open desktop SSE: %v", err)
	}
	defer resp.Body.Close()
	<-sseStarted

	// Switch workspace with cancelExistingStreams=false (retaining gen 1 stream).
	if gen, err := srv.UpdateWorkspace(upURL, testUpstreamToken, false); err != nil || gen != 2 {
		t.Fatalf("UpdateWorkspace failed: gen=%d err=%v", gen, err)
	}

	// Closing Server MUST cancel the retained gen 1 desktop SSE stream immediately!
	_ = srv.Close()
	select {
	case <-upstreamCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("Server.Close did not cancel retained desktop SSE stream from earlier workspace")
	}
}
