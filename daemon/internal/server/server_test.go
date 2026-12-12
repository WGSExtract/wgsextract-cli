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
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

var testDesktopToken = strings.Repeat("t", 32)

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
	nextDir, classicWebDir, classicDistDir := setupUIFixtures(t)

	outsideFile := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outsideFile, []byte("secret"), 0o600); err != nil {
		t.Fatalf("write outside: %v", err)
	}
	_ = os.Symlink(outsideFile, filepath.Join(nextDir, "leak.txt"))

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
	// Upstream mock serving /v1/library and /v1/jobs/qc1/events (SSE).
	var upstreamCanceled atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
		time.Sleep(10 * time.Millisecond)
	}
	if got := upstreamCanceled.Load(); got < 3 {
		t.Fatalf("expected >=3 canceled upstream SSE handlers, got %d", got)
	}
}

func TestRemotePortConflictRollsBackConfig(t *testing.T) {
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

func TestV1ProxyKeepAliveLockFreeSSEAndClientDisconnectCleanup(t *testing.T) {
	var upstreamConns atomic.Int64
	sseReady := make(chan struct{})
	sseRelease := make(chan struct{})
	disconnectCanceled := make(chan struct{}, 1)

	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
		APIToken:    testDesktopToken,
		UpstreamURL: upURL,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)

	// 1. Verify HTTP/1.1 keep-alive connection reuse on repeated /v1/health calls.
	for i := 0; i < 5; i++ {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/health", nil)
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /v1/health #%d: %v", i, err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("unexpected /v1/health status %d", resp.StatusCode)
		}
	}
	if conns := upstreamConns.Load(); conns != 1 {
		t.Fatalf("expected 1 pooled keep-alive upstream connection for 5 requests, got %d", conns)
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
		doneUpdate <- srv.UpdateWorkspace(upURL, false)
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
