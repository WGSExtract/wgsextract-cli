package server

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func setupNextFixture(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "index.html"), []byte("<!doctype html><div id=app>Next SPA</div>"), 0o644); err != nil {
		t.Fatalf("write index.html: %v", err)
	}
	assets := filepath.Join(dir, "assets")
	if err := os.MkdirAll(assets, 0o755); err != nil {
		t.Fatalf("mkdir assets: %v", err)
	}
	if err := os.WriteFile(filepath.Join(assets, "bundle.js"), []byte("export const ok = true;"), 0o644); err != nil {
		t.Fatalf("write bundle.js: %v", err)
	}
	return dir
}

func TestNextStaticSPAAndConfinement(t *testing.T) {
	nextDir := setupNextFixture(t)
	outsideFile := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outsideFile, []byte("secret"), 0o600); err != nil {
		t.Fatalf("write outside: %v", err)
	}
	_ = os.Symlink(outsideFile, filepath.Join(nextDir, "leak.txt"))

	srv, err := New(Config{APIToken: "tok", NextDistDir: nextDir})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// Root /next/ serves index.html
	resp, err := http.Get(ts.URL + "/next/")
	if err != nil {
		t.Fatalf("GET /next/: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "Next SPA") {
		t.Fatalf("unexpected /next/ response: %d %q", resp.StatusCode, body)
	}

	// SPA deep route falls back to index.html
	resp, err = http.Get(ts.URL + "/next/library/person-1")
	if err != nil {
		t.Fatalf("GET /next/library/person-1: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "Next SPA") {
		t.Fatalf("expected SPA fallback, got %d %q", resp.StatusCode, body)
	}

	// Symlink escape inside /next/ is blocked (404)
	resp, err = http.Get(ts.URL + "/next/leak.txt")
	if err != nil {
		t.Fatalf("GET /next/leak.txt: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 on symlink escape, got %d", resp.StatusCode)
	}
}

func TestRemoteAccessScryptLoginAndSessionCookie(t *testing.T) {
	const nodeHash = "scrypt$ln=15,r=8,p=1$ASNFZ4mrze8BI0VniavN7w$qclfEeo3QY-d5eK-_h30FZWD3M-Z0hMki_QzOysyBo4"
	srv, err := New(Config{
		APIToken:           "desktop-token",
		RemotePasswordHash: nodeHash,
		ListenPort:         49152,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// Wrong password -> 401
	resp, err := http.Post(ts.URL+"/api/remote-access/login", "application/json", strings.NewReader(`{"password":"wrong-password"}`))
	if err != nil {
		t.Fatalf("POST login wrong: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for wrong password, got %d", resp.StatusCode)
	}

	// Correct Node-hashed password -> 200 + port-scoped HttpOnly SameSite=Strict cookie
	resp, err = http.Post(ts.URL+"/api/remote-access/login", "application/json", strings.NewReader(`{"password":"wgse-poc-password-2026"}`))
	if err != nil {
		t.Fatalf("POST login ok: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 for valid password, got %d", resp.StatusCode)
	}
	cookies := resp.Cookies()
	if len(cookies) != 1 || cookies[0].Name != "wgse_session_49152" || !cookies[0].HttpOnly || cookies[0].SameSite != http.SameSiteStrictMode {
		t.Fatalf("unexpected session cookies: %+v", cookies)
	}

	// Authenticated status check with cookie succeeds
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/remote-access/status", nil)
	req.AddCookie(cookies[0])
	statusResp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET status: %v", err)
	}
	statusResp.Body.Close()
	if statusResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on status with valid session cookie, got %d", statusResp.StatusCode)
	}

	// Logout revokes session
	logoutReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/remote-access/logout", nil)
	logoutReq.AddCookie(cookies[0])
	logoutResp, err := http.DefaultClient.Do(logoutReq)
	if err != nil {
		t.Fatalf("POST logout: %v", err)
	}
	logoutResp.Body.Close()

	statusResp2, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET status after logout: %v", err)
	}
	statusResp2.Body.Close()
	if statusResp2.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 after logout, got %d", statusResp2.StatusCode)
	}
}

func TestNativePickerEndpointIntegration(t *testing.T) {
	const token = "tauri-launch-token"
	pickedPath := filepath.Join(t.TempDir(), "sample.cram")
	// Mock Tauri native_picker.rs loopback HTTP server.
	mockPicker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/pick" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get(auth.APITokenHeader) != token {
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
		APIToken:         token,
		NativePickerPort: pickerPort,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// Unauthenticated request -> 403
	resp, err := http.Post(ts.URL+"/api/path/pick", "application/json", strings.NewReader(`{"kind":"file"}`))
	if err != nil {
		t.Fatalf("POST unauth: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 without token, got %d", resp.StatusCode)
	}

	// Authenticated request -> forwards to Tauri native picker
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/path/pick", bytes.NewBufferString(`{"kind":"file","title":"Choose BAM/CRAM"}`))
	req.Header.Set(auth.APITokenHeader, token)
	req.Header.Set("Content-Type", "application/json")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /api/path/pick: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", resp.StatusCode)
	}
	var payload map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("decode picker JSON: %v", err)
	}
	if payload["path"] != pickedPath || payload["cancelled"] != false {
		t.Fatalf("unexpected picker response: %+v", payload)
	}
}

func TestV1ProxyKeepAliveAndLockFreeSSE(t *testing.T) {
	const token = "desktop-token"
	var upstreamConns atomic.Int64
	sseReady := make(chan struct{})
	sseRelease := make(chan struct{})

	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/jobs/job-1/events" {
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			flusher := w.(http.Flusher)
			fmt.Fprint(w, "data: {\"event\":\"started\"}\n\n")
			flusher.Flush()
			close(sseReady)
			select {
			case <-sseRelease:
				fmt.Fprint(w, "data: {\"event\":\"done\"}\n\n")
				flusher.Flush()
			case <-r.Context().Done():
			}
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"ok":true}`)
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
		APIToken:    token,
		UpstreamURL: upURL,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// 1. Verify HTTP/1.1 keep-alive connection reuse on repeated /v1/health calls.
	for i := 0; i < 5; i++ {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/health", nil)
		req.Header.Set(auth.APITokenHeader, token)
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
	sseReq.Header.Set(auth.APITokenHeader, token)
	sseResp, err := http.DefaultClient.Do(sseReq)
	if err != nil {
		t.Fatalf("GET SSE: %v", err)
	}
	defer sseResp.Body.Close()

	reader := bufio.NewReader(sseResp.Body)
	firstLine, err := reader.ReadString('\n')
	if err != nil {
		t.Fatalf("read first SSE line: %v", err)
	}
	if !strings.Contains(firstLine, `"started"`) {
		t.Fatalf("unexpected first SSE line: %q", firstLine)
	}
	<-sseReady

	// While SSE is open and active, UpdateWorkspace (write lock) MUST complete immediately!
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
		t.Fatal("UpdateWorkspace blocked while SSE stream was open (#2648 regression!)")
	}

	// Release SSE and verify second streamed event arrives cleanly.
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
}
