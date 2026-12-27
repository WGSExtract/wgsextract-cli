package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

func computeWGSEFP1(t *testing.T, filePath string) string {
	t.Helper()
	data, err := os.ReadFile(filePath)
	if err != nil {
		t.Fatalf("read file for fp1: %v", err)
	}
	h := sha256.New()
	_, _ = fmt.Fprintf(h, "wgse-fp1\x00%d\x00", len(data))
	h.Write(data)
	return "wgse-fp1:" + hex.EncodeToString(h.Sum(nil))
}

func doRawJSON(t *testing.T, client *http.Client, method, rawURL string, payload any, headers map[string]string) (*http.Response, []byte) {
	t.Helper()
	var bodyReader io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal payload: %v", err)
		}
		bodyReader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, rawURL, bodyReader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if method == http.MethodPost {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, rawURL, err)
	}
	data, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		t.Fatalf("read response body: %v", err)
	}
	return resp, data
}

func makeRemoteSessionCookie(t *testing.T, ts *httptest.Server, client *http.Client) *http.Cookie {
	t.Helper()
	resp, body := doRawJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/login",
		map[string]any{"password": "test-password-123"},
		map[string]string{"X-Forwarded-For": "10.0.0.5"},
	)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("remote login failed: %d %s", resp.StatusCode, string(body))
	}
	for _, c := range resp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			return c
		}
	}
	t.Fatalf("remote login did not set %s cookie", auth.RemoteSessionCookie)
	return nil
}

func TestParseByteRangeLimitsAndEdgeCases(t *testing.T) {
	t.Parallel()
	// Whole file <= 32 MiB succeeds; > 32 MiB fails on GET, succeeds on HEAD.
	if s, e, p, ok := ParseByteRange("", 100, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok || s != 0 || e != 99 || p {
		t.Fatalf("unexpected whole-file range: %d %d %v %v", s, e, p, ok)
	}
	if _, _, _, ok := ParseByteRange("", viewerMaxFallbackBytes+1, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); ok {
		t.Fatalf("expected whole-file > 32 MiB GET to fail")
	}
	if s, e, p, ok := ParseByteRange("", viewerMaxFallbackBytes+1, true, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok || s != 0 || e != viewerMaxFallbackBytes || p {
		t.Fatalf("expected HEAD without Range to succeed for >32 MiB file")
	}

	// Closed range up to 64 MiB succeeds; >64 MiB fails on GET, succeeds on HEAD.
	size := int64(100 << 20)
	if s, e, p, ok := ParseByteRange(fmt.Sprintf("bytes=0-%d", viewerMaxClosedRangeBytes-1), size, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok || s != 0 || e != viewerMaxClosedRangeBytes-1 || !p {
		t.Fatalf("expected 64 MiB closed range to succeed")
	}
	if _, _, _, ok := ParseByteRange(fmt.Sprintf("bytes=0-%d", viewerMaxClosedRangeBytes), size, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); ok {
		t.Fatalf("expected >64 MiB closed range GET to fail")
	}
	if _, _, _, ok := ParseByteRange(fmt.Sprintf("bytes=0-%d", viewerMaxClosedRangeBytes), size, true, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok {
		t.Fatalf("expected >64 MiB closed range HEAD to succeed")
	}

	// Open-ended and suffix ranges capped at 32 MiB on GET.
	if _, _, _, ok := ParseByteRange("bytes=0-", size, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); ok {
		t.Fatalf("expected >32 MiB open-ended range GET to fail")
	}
	if _, _, _, ok := ParseByteRange(fmt.Sprintf("bytes=-%d", viewerMaxFallbackBytes+1), size, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); ok {
		t.Fatalf("expected >32 MiB suffix range GET to fail")
	}
	if s, e, p, ok := ParseByteRange("bytes=-5", 10, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok || s != 5 || e != 9 || !p {
		t.Fatalf("unexpected suffix range: %d %d %v %v", s, e, p, ok)
	}
	// Empty file with Range -> 416; without Range -> 200.
	if _, _, _, ok := ParseByteRange("bytes=0-0", 0, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); ok {
		t.Fatalf("expected empty file range to fail")
	}
	if _, _, _, ok := ParseByteRange("", 0, false, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes); !ok {
		t.Fatalf("expected empty file whole read to succeed")
	}
}

func TestViewerFileRangeStreamingAndConfinement(t *testing.T) {
	t.Parallel()
	allowedRoot := realServerTempDir(t)
	outsideRoot := realServerTempDir(t)

	sampleContent := []byte("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
	samplePath := filepath.Join(allowedRoot, "sample.bam")
	if err := os.WriteFile(samplePath, sampleContent, 0o644); err != nil {
		t.Fatal(err)
	}
	emptyPath := filepath.Join(allowedRoot, "empty.bam")
	if err := os.WriteFile(emptyPath, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	outsideFile := filepath.Join(outsideRoot, "secret.bam")
	if err := os.WriteFile(outsideFile, []byte("SECRET"), 0o644); err != nil {
		t.Fatal(err)
	}
	subDir := filepath.Join(allowedRoot, "subdir")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatal(err)
	}
	symlinkEscape := filepath.Join(allowedRoot, "escape.bam")
	if runtime.GOOS != "windows" {
		if err := os.Symlink(outsideFile, symlinkEscape); err != nil {
			t.Fatal(err)
		}
	}

	fastCrypto := fastTestPasswordCrypto()
	hash, err := fastCrypto.HashPassword("test-password-123")
	if err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: hash,
		PasswordCrypto:     &fastCrypto,
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{allowedRoot},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := ts.Client()
	remoteCookie := makeRemoteSessionCookie(t, ts, client)

	// 1. Full GET
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !bytes.Equal(body, sampleContent) {
		t.Fatalf("full GET failed: %d %q", resp.StatusCode, string(body))
	}
	if resp.Header.Get("Accept-Ranges") != "bytes" || resp.Header.Get("ETag") == "" || resp.Header.Get("Content-Type") != "application/octet-stream" {
		t.Fatalf("unexpected headers: %+v", resp.Header)
	}

	// 2. Closed byte range GET
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Range", "bytes=10-19")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusPartialContent || string(body) != "ABCDEFGHIJ" {
		t.Fatalf("range GET failed: %d %q", resp.StatusCode, string(body))
	}
	if resp.Header.Get("Content-Range") != fmt.Sprintf("bytes 10-19/%d", len(sampleContent)) {
		t.Fatalf("unexpected Content-Range: %q", resp.Header.Get("Content-Range"))
	}

	// 3. Suffix byte range GET
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Range", "bytes=-6")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusPartialContent || string(body) != "UVWXYZ" {
		t.Fatalf("suffix range GET failed: %d %q", resp.StatusCode, string(body))
	}

	// 4. HEAD returns Content-Length with empty body
	req, _ = http.NewRequest(http.MethodHead, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || len(body) != 0 || resp.Header.Get("Content-Length") != fmt.Sprintf("%d", len(sampleContent)) {
		t.Fatalf("HEAD failed: %d len=%d cl=%q", resp.StatusCode, len(body), resp.Header.Get("Content-Length"))
	}

	// 5. Unsatisfiable range -> 416
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Range", "bytes=9999-10000")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusRequestedRangeNotSatisfiable || resp.Header.Get("Content-Range") != fmt.Sprintf("bytes */%d", len(sampleContent)) {
		t.Fatalf("expected 416 with Content-Range bytes */%d, got %d %q", len(sampleContent), resp.StatusCode, resp.Header.Get("Content-Range"))
	}

	// 6. Empty file GET -> 200; Range -> 416
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(emptyPath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, _ = client.Do(req)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("empty file GET status = %d", resp.StatusCode)
	}

	// 7. Security checks: outside root, symlink escape, traversal, directory, missing, extra param, remote session
	for _, tc := range []struct {
		name   string
		query  string
		wantSt int
	}{
		{"outside root", "path=" + url.QueryEscape(outsideFile), http.StatusForbidden},
		{"traversal", "path=" + url.QueryEscape(filepath.Join(allowedRoot, "..", filepath.Base(outsideRoot), "secret.bam")), http.StatusForbidden},
		{"directory", "path=" + url.QueryEscape(subDir), http.StatusForbidden},
		{"missing", "path=" + url.QueryEscape(filepath.Join(allowedRoot, "missing.bam")), http.StatusNotFound},
		{"extra query param", "path=" + url.QueryEscape(samplePath) + "&extra=1", http.StatusBadRequest},
		{"missing path", "", http.StatusBadRequest},
	} {
		r, _ := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?"+tc.query, nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if r.StatusCode != tc.wantSt {
			t.Fatalf("viewer-file %s: got %d, want %d", tc.name, r.StatusCode, tc.wantSt)
		}
	}
	if runtime.GOOS != "windows" {
		r, _ := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(symlinkEscape), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if r.StatusCode != http.StatusForbidden {
			t.Fatalf("symlink escape must return 403, got %d", r.StatusCode)
		}
	}
	// Remote session must never access /v1/viewer-file.
	remReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(samplePath), nil)
	remReq.AddCookie(remoteCookie)
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remResp, _ := client.Do(remReq)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote /v1/viewer-file must return 403, got %d", remResp.StatusCode)
	}
}

func TestV1JobRerunAndBrowsePicker(t *testing.T) {
	t.Parallel()
	allowedRoot := t.TempDir()
	allowedRootCanon, _ := filepath.EvalSymlinks(allowedRoot)
	rootHashBytes := sha256.Sum256([]byte(allowedRootCanon))
	rootHash := hex.EncodeToString(rootHashBytes[:])

	planHash := strings.Repeat("a", 64)
	var (
		mu             sync.Mutex
		rerunPlanMode  = "offline"
		netMode        = "off"
		dispatchedURLs []string
		lastAuthHeader string
	)

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		lastAuthHeader = r.Header.Get("Authorization")
		mode := rerunPlanMode
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{allowedRootCanon}})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/browse":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"entries": []map[string]any{
					{"root": rootHash, "path": "data/sample.bam", "name": "sample.bam", "kind": "file"},
					{"root": rootHash, "path": "../escape.bam", "name": "escape.bam", "kind": "file"},
					{"root": strings.Repeat("f", 64), "path": "unknown.bam", "name": "unknown.bam", "kind": "file"},
				},
				"truncated": false,
			})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job1/rerun":
			switch mode {
			case "offline":
				_ = json.NewEncoder(w).Encode(map[string]any{"kind": "offline"})
			case "online-only":
				w.WriteHeader(http.StatusConflict)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"error": map[string]any{"code": "file_online_only", "message": "File is online-only"},
				})
			case "public-download":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"kind":           "public-download",
					"plan":           planHash,
					"origins":        []string{"https://example.org"},
					"files":          []string{"ref.fa.gz"},
					"folders":        []string{allowedRootCanon},
					"download_bytes": 1024,
					"licences":       []string{"CC0"},
				})
			}
		case r.Method == http.MethodPost && r.URL.Path == "/v1/jobs/job1/rerun":
			mu.Lock()
			dispatchedURLs = append(dispatchedURLs, r.URL.RequestURI())
			mu.Unlock()
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "job2", "status": "queued"})
		default:
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"code": "not_found", "message": "not found"}})
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("test-password-123")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      "daemon-secret-bearer",
		RemotePasswordHash: hash,
		PasswordCrypto:     &fastCrypto,
		EffectiveNetworkMode: func() string {
			mu.Lock()
			defer mu.Unlock()
			return netMode
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := ts.Client()
	remoteCookie := makeRemoteSessionCookie(t, ts, client)

	// 1. /v1/browse?picker=1 resolves safe entries and filters out traversal/unknown roots.
	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/browse?picker=1&root="+rootHash+"&path=data&files=all", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"Authorization":     "Bearer client-spoofed",
	})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("browse picker failed: %d %s", resp.StatusCode, string(body))
	}
	var browseOut struct {
		Entries []browseEntry `json:"entries"`
		Folder  string        `json:"folder"`
	}
	if err := json.Unmarshal(body, &browseOut); err != nil {
		t.Fatal(err)
	}
	if len(browseOut.Entries) != 1 || browseOut.Entries[0].Absolute != filepath.Join(allowedRootCanon, "data", "sample.bam") {
		t.Fatalf("unexpected browse entries: %+v", browseOut.Entries)
	}
	if browseOut.Folder != filepath.Join(allowedRootCanon, "data") {
		t.Fatalf("unexpected browse folder: %q", browseOut.Folder)
	}
	mu.Lock()
	gotAuth := lastAuthHeader
	mu.Unlock()
	if gotAuth != "Bearer daemon-secret-bearer" {
		t.Fatalf("expected daemon-held bearer, got %q", gotAuth)
	}

	// Bad browse picker query params -> 400.
	for _, badQ := range []string{"picker=2", "picker=1&files=bad", "picker=1&extra=1"} {
		r, _ := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/browse?"+badQ, nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if r.StatusCode != http.StatusBadRequest {
			t.Fatalf("browse %s: expected 400, got %d", badQ, r.StatusCode)
		}
	}

	// 2. Offline rerun
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{"resume": false}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("offline rerun failed: %d %s", resp.StatusCode, string(body))
	}
	mu.Lock()
	if len(dispatchedURLs) != 1 || dispatchedURLs[0] != "/v1/jobs/job1/rerun?offline=1" {
		t.Fatalf("unexpected dispatched offline rerun URL: %v", dispatchedURLs)
	}
	rerunPlanMode = "online-only"
	mu.Unlock()

	// 3. Online-only disclosure on resume -> 409
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{"resume": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict || !strings.Contains(string(body), "file_online_only") {
		t.Fatalf("expected 409 online-only disclosure, got %d %s", resp.StatusCode, string(body))
	}

	// 4. Public-download with network=off -> 403 job_network_blocked
	mu.Lock()
	rerunPlanMode = "public-download"
	netMode = "off"
	mu.Unlock()
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{"resume": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden || !strings.Contains(string(body), "job_network_blocked") {
		t.Fatalf("expected 403 job_network_blocked, got %d %s", resp.StatusCode, string(body))
	}

	// 5. Public-download with network=low -> 409 consent ticket -> approve -> dispatch -> replay fails
	mu.Lock()
	netMode = "low"
	mu.Unlock()
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{"resume": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 consent challenge, got %d %s", resp.StatusCode, string(body))
	}
	var consentResp struct {
		Consent struct {
			Approval string `json:"approval"`
			Mode     string `json:"mode"`
		} `json:"consent"`
	}
	if err := json.Unmarshal(body, &consentResp); err != nil || consentResp.Consent.Approval == "" || consentResp.Consent.Mode != "low" {
		t.Fatalf("invalid consent payload: %s", string(body))
	}
	ticket := consentResp.Consent.Approval

	// Present valid approval ticket -> dispatches!
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{
		"resume":   true,
		"approval": ticket,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("approved rerun failed: %d %s", resp.StatusCode, string(body))
	}
	mu.Lock()
	lastDispatch := dispatchedURLs[len(dispatchedURLs)-1]
	mu.Unlock()
	if !strings.Contains(lastDispatch, "allow_large_download=1") || !strings.Contains(lastDispatch, "network=low") || !strings.Contains(lastDispatch, "plan="+planHash) {
		t.Fatalf("unexpected approved rerun query: %q", lastDispatch)
	}

	// Replaying the consumed single-use ticket MUST return 409 again!
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", map[string]any{
		"resume":   true,
		"approval": ticket,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("replayed rerun ticket must return 409, got %d", resp.StatusCode)
	}

	// Remote session cannot call rerun or browse picker.
	remReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/jobs/job1/rerun", strings.NewReader(`{"resume":false}`))
	remReq.Header.Set("Content-Type", "application/json")
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remReq.AddCookie(remoteCookie)
	remResp, _ := client.Do(remReq)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote rerun must return 403, got %d", remResp.StatusCode)
	}
}

func TestNextJobResultsFilesAndPhotoAdapters(t *testing.T) {
	t.Parallel()
	wsDir := t.TempDir()
	allowedRoot := filepath.Join(wsDir, "outputs")
	if err := os.MkdirAll(allowedRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	allowedRootCanon, _ := filepath.EvalSymlinks(allowedRoot)
	cfgPath := filepath.Join(wsDir, "config.toml")
	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("test-password-123")
	if err := auth.WriteRemoteAccessConfig(cfgPath, true, hash); err != nil {
		t.Fatal(err)
	}

	// Create artifact files inside allowedRoot.
	htmlFile := filepath.Join(allowedRootCanon, "summary.html")
	_ = os.WriteFile(htmlFile, []byte("<html><body>hello</body></html>"), 0o644)
	htmlStat, _ := os.Stat(htmlFile)
	htmlMtime := htmlStat.ModTime().UTC().Format(time.RFC3339Nano)
	htmlSize := htmlStat.Size()

	pairsFile := filepath.Join(allowedRootCanon, "pairs.tsv")
	_ = os.WriteFile(pairsFile, []byte("sample_a\tsample_b\tkinship\nA\tB\t0.25\n"), 0o644)
	pairsStat, _ := os.Stat(pairsFile)
	pairsMtime := pairsStat.ModTime().UTC().Format(time.RFC3339Nano)
	pairsSize := pairsStat.Size()

	var segmentOutputs []map[string]any
	for _, output := range []struct{ name, role, content string }{
		{"segments.tsv", "segments", "chromosome\tstart\tend\n1\t1\t9000000\n"},
		{"summary.json", "segments_summary", `{"segment_total_cm":10.5}`},
	} {
		file := filepath.Join(allowedRootCanon, output.name)
		if err := os.WriteFile(file, []byte(output.content), 0o644); err != nil {
			t.Fatal(err)
		}
		stat, err := os.Stat(file)
		if err != nil {
			t.Fatal(err)
		}
		segmentOutputs = append(segmentOutputs, map[string]any{
			"path": file, "canonical_path": file, "role": output.role, "exists": true,
			"size_bytes": stat.Size(), "mtime": stat.ModTime().UTC().Format(time.RFC3339Nano),
		})
	}

	reportFile := filepath.Join(allowedRootCanon, "sample_personal_report.json")
	_ = os.WriteFile(reportFile, []byte(`{"section":"overview"}`), 0o644)
	reportStat, _ := os.Stat(reportFile)
	reportMtime := reportStat.ModTime().UTC().Format(time.RFC3339Nano)
	reportSize := reportStat.Size()

	variantsFile := filepath.Join(allowedRootCanon, "sample_variants.sqlite")
	_ = os.WriteFile(variantsFile, []byte("SQLite format 3\x00"), 0o644)
	variantsStat, _ := os.Stat(variantsFile)
	variantsMtime := variantsStat.ModTime().UTC().Format(time.RFC3339Nano)
	variantsSize := variantsStat.Size()

	inputFile := filepath.Join(allowedRootCanon, "raw_input.txt")
	_ = os.WriteFile(inputFile, []byte("rs1\t1\t100\tAA\n"), 0o644)
	inputStat, _ := os.Stat(inputFile)
	inputMtime := inputStat.ModTime().UTC().Format(time.RFC3339Nano)
	inputSize := inputStat.Size()
	inputFP := computeWGSEFP1(t, inputFile)
	htmlFP := computeWGSEFP1(t, htmlFile)

	// Library file ID = sha256(location)
	libHashBytes := sha256.Sum256([]byte(htmlFile))
	libFileID := hex.EncodeToString(libHashBytes[:])

	jobStarted := time.Now().Add(2 * time.Second).UTC().Format(time.RFC3339Nano)
	jobFinished := time.Now().Add(3 * time.Second).UTC().Format(time.RFC3339Nano)

	var (
		mu             sync.Mutex
		launchedCmds   []opener.Command
		lastPhotoQuery string
		lastVarQuery   string
		lastRepQuery   string
	)

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer daemon-secret-bearer" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch r.URL.Path {
		case "/v1":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{allowedRootCanon}})
		case "/v1/jobs/job-micro":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "job-micro", "op": "microarray/make", "status": "succeeded",
				"started": jobStarted, "finished": jobFinished,
				"params": map[string]any{"input": inputFile},
				"result": map[string]any{
					"provenance": map[string]any{"tool": "wgsextract"},
					"inputs": []map[string]any{{
						"path": inputFile, "canonical_path": inputFile, "role": "input",
						"exists": true, "size_bytes": inputSize, "mtime": inputMtime, "fingerprint": inputFP,
					}},
					"outputs": []map[string]any{{
						"path": htmlFile, "canonical_path": htmlFile, "role": "report",
						"exists": true, "size_bytes": htmlSize, "mtime": htmlMtime, "fingerprint": htmlFP,
					}},
				},
			})
		case "/v1/jobs/job-relate":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "job-relate", "op": "ancestry/relate", "status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path": pairsFile, "canonical_path": pairsFile, "role": "relate_pairs",
						"exists": true, "size_bytes": pairsSize, "mtime": pairsMtime,
					}},
				},
			})
		case "/v1/jobs/job-segments":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "job-segments", "op": "qc/segments", "status": "succeeded",
				"result": map[string]any{"outputs": segmentOutputs},
			})
		case "/v1/jobs/job-report":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "job-report", "op": "report/make", "status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path": reportFile, "canonical_path": reportFile, "role": "report_json",
						"exists": true, "size_bytes": reportSize, "mtime": reportMtime,
					}},
				},
			})
		case "/v1/jobs/job-variants":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "job-variants", "op": "vcf/export", "status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path": variantsFile, "canonical_path": variantsFile, "role": "variant_database",
						"exists": true, "size_bytes": variantsSize, "mtime": variantsMtime,
					}},
				},
			})
		case "/v1/report":
			mu.Lock()
			lastRepQuery = r.URL.RawQuery
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"report": "ok"})
		case "/v1/variants":
			mu.Lock()
			lastVarQuery = r.URL.RawQuery
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"rows": []any{}})
		case "/v1/jobs/job-micro/log":
			w.Header().Set("Content-Type", "text/plain")
			w.Header().Set("X-WGSE-Log-Truncated", "0")
			_, _ = w.Write([]byte("line1\nline2\n"))
		case "/v1/library":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"people": []any{},
				"unassigned": []map[string]any{{
					"id": libFileID, "name": "summary.html", "location": htmlFile,
					"size_bytes": htmlSize, "status": "ready",
				}},
			})
		case "/v1/library/people/" + strings.Repeat("a", 32) + "/photo":
			mu.Lock()
			lastPhotoQuery = r.URL.RawQuery
			mu.Unlock()
			w.Header().Set("Content-Type", "image/png")
			_, _ = w.Write([]byte("PNGDATA"))
		default:
			w.WriteHeader(http.StatusNotFound)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"error": "not found"})
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:       testDesktopToken,
		UpstreamURL:    upURL,
		UpstreamToken:  "daemon-secret-bearer",
		ConfigFilePath: cfgPath,
		WorkspaceDir:   wsDir,
		BundleRoot:     wsDir,
		PasswordCrypto: &fastCrypto,
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			mu.Lock()
			launchedCmds = append(launchedCmds, cmd)
			mu.Unlock()
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := ts.Client()
	remoteCookie := makeRemoteSessionCookie(t, ts, client)

	// 1. Desktop GET /api/next/jobs/job-micro/outputs -> returns receipt, folderReceipt, source
	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-micro/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("outputs failed: %d %s", resp.StatusCode, string(body))
	}
	var outResp struct {
		Files []struct {
			Receipt  string `json:"receipt"`
			Name     string `json:"name"`
			State    string `json:"state"`
			Viewable bool   `json:"viewable"`
		} `json:"files"`
		FolderReceipt string `json:"folderReceipt"`
		Source        *struct {
			ID      string `json:"id"`
			Name    string `json:"name"`
			Receipt string `json:"receipt"`
		} `json:"source"`
	}
	if err := json.Unmarshal(body, &outResp); err != nil {
		t.Fatal(err)
	}
	if len(outResp.Files) != 1 || outResp.Files[0].State != "available" || !outResp.Files[0].Viewable || outResp.FolderReceipt == "" || outResp.Source == nil {
		t.Fatalf("unexpected desktop outputs payload: %s", string(body))
	}
	fileReceipt := outResp.Files[0].Receipt
	sourceReceipt := outResp.Source.Receipt

	// Remote GET /api/next/jobs/job-micro/outputs -> succeeds WITHOUT folderReceipt or source!
	remReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/job-micro/outputs", nil)
	remReq.AddCookie(remoteCookie)
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remResp, _ := client.Do(remReq)
	remBody, _ := io.ReadAll(remResp.Body)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusOK || strings.Contains(string(remBody), "folderReceipt") || strings.Contains(string(remBody), `"source"`) {
		t.Fatalf("unexpected remote outputs response: %d %s", remResp.StatusCode, string(remBody))
	}

	// 2. Desktop POST reveal & source reuse
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/jobs/job-micro/outputs/"+fileReceipt+"/reveal", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("reveal output failed: %d", resp.StatusCode)
	}
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/jobs/job-micro/source/"+sourceReceipt+"/reuse", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "raw_input.txt") {
		t.Fatalf("source reuse failed: %d %s", resp.StatusCode, string(body))
	}

	// 3. Desktop provenance & current (wgse-fp1 verification)
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-micro/provenance", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "wgsextract") {
		t.Fatalf("provenance failed: %d %s", resp.StatusCode, string(body))
	}
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-micro/current", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"current":true`) {
		t.Fatalf("current check failed: %d %s", resp.StatusCode, string(body))
	}

	// 4. Relatedness adapter (both desktop and remote)
	remReq, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/job-relate/relatedness", nil)
	remReq.AddCookie(remoteCookie)
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remResp, _ = client.Do(remReq)
	remBody, _ = io.ReadAll(remResp.Body)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusOK || !strings.Contains(string(remBody), "0.25") {
		t.Fatalf("remote relatedness failed: %d %s", remResp.StatusCode, string(remBody))
	}

	// Shared DNA adapter: the saved table and summary, on this computer only.
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-segments/segments", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	var shared struct {
		Segments string             `json:"segments"`
		Summary  map[string]float64 `json:"summary"`
	}
	if err := json.Unmarshal(body, &shared); err != nil || resp.StatusCode != http.StatusOK ||
		!strings.Contains(shared.Segments, "9000000") || shared.Summary["segment_total_cm"] != 10.5 {
		t.Fatalf("segments failed: %d %s (%v)", resp.StatusCode, string(body), err)
	}
	if resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-relate/segments", nil, map[string]string{auth.APITokenHeader: testDesktopToken}); resp.StatusCode != http.StatusNotFound {
		t.Fatalf("segments of a relatedness job = %d, want 404", resp.StatusCode)
	}
	remReq, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/job-segments/segments", nil)
	remReq.AddCookie(remoteCookie)
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remResp, _ = client.Do(remReq)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote segments = %d, want 403", remResp.StatusCode)
	}

	// 5. Report & Variants adapters (remote + desktop + /v1/jobs/{id}/...)
	remReq, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/job-report/report?section=overview", nil)
	remReq.AddCookie(remoteCookie)
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remResp, _ = client.Do(remReq)
	remBody, _ = io.ReadAll(remResp.Body)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusOK || !strings.Contains(string(remBody), `"report":"ok"`) {
		t.Fatalf("remote report failed: %d %s", remResp.StatusCode, string(remBody))
	}
	mu.Lock()
	repQ := lastRepQuery
	mu.Unlock()
	if !strings.Contains(repQ, "section=overview") || !strings.Contains(repQ, "path=") {
		t.Fatalf("unexpected upstream report query: %q", repQ)
	}

	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/jobs/job-variants/variants?gene=BRCA1", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("v1 variants failed: %d %s", resp.StatusCode, string(body))
	}
	mu.Lock()
	varQ := lastVarQuery
	mu.Unlock()
	if !strings.Contains(varQ, "gene=BRCA1") || !strings.Contains(varQ, "limit=25") || !strings.Contains(varQ, "path=") {
		t.Fatalf("unexpected upstream variants query: %q", varQ)
	}
	// Reject invalid filter query parameter -> 400.
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-variants/variants?path=/etc/passwd", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("variants with injected path param must return 400, got %d", resp.StatusCode)
	}

	// 6. Job log + full log HMAC download ticket
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-micro/log", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || string(body) != "line1\nline2\n" {
		t.Fatalf("job log failed: %d %q", resp.StatusCode, string(body))
	}
	fullLogPath := resp.Header.Get("X-WGSE-Full-Log")
	if !strings.HasPrefix(fullLogPath, "/next-job-log/job-micro/") {
		t.Fatalf("missing X-WGSE-Full-Log header: %q", fullLogPath)
	}
	// Ordinary browser navigation to the ticketed /next-job-log/... URL does NOT carry X-GFC-Token.
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+fullLogPath, nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(resp.Header.Get("Content-Disposition"), "job-micro.log") {
		t.Fatalf("full log download without X-GFC-Token failed: %d disp=%q body=%q", resp.StatusCode, resp.Header.Get("Content-Disposition"), string(body))
	}

	// 7. Next file routes: POST view grant cookie -> top-level GET without X-GFC-Token!
	viewPath := "/api/next/files/jobs/job-micro/" + fileReceipt + "/view"
	grantReq, _ := http.NewRequest(http.MethodPost, ts.URL+viewPath, nil)
	grantReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	grantReq.Header.Set("Content-Type", "application/json")
	grantResp, err := client.Do(grantReq)
	if err != nil {
		t.Fatal(err)
	}
	grantResp.Body.Close()
	if grantResp.StatusCode != http.StatusOK {
		t.Fatalf("POST file view grant failed: %d", grantResp.StatusCode)
	}
	var fileCookie *http.Cookie
	for _, c := range grantResp.Cookies() {
		if c.Name == fileNavigationCookieName {
			fileCookie = c
		}
	}
	if fileCookie == nil || !fileCookie.HttpOnly || fileCookie.Path != viewPath {
		t.Fatalf("unexpected file navigation cookie: %+v", fileCookie)
	}
	// Top-level GET with ONLY wgse_file cookie (NO X-GFC-Token) -> 200 with sandbox CSP!
	navReq, _ := http.NewRequest(http.MethodGet, ts.URL+viewPath, nil)
	navReq.AddCookie(fileCookie)
	navResp, err := client.Do(navReq)
	if err != nil {
		t.Fatal(err)
	}
	navBody, _ := io.ReadAll(navResp.Body)
	navResp.Body.Close()
	if navResp.StatusCode != http.StatusOK || string(navBody) != "<html><body>hello</body></html>" {
		t.Fatalf("top-level file view failed: %d %q", navResp.StatusCode, string(navBody))
	}
	if !strings.Contains(navResp.Header.Get("Content-Security-Policy"), "sandbox") {
		t.Fatalf("HTML inline view must set sandbox CSP, got %q", navResp.Header.Get("Content-Security-Policy"))
	}

	// Library file open (desktop only) launches detached opener; remote gets 403.
	openPath := "/api/next/files/library/" + libFileID + "/open"
	openReq, _ := http.NewRequest(http.MethodPost, ts.URL+openPath, nil)
	openReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	openReq.Header.Set("Content-Type", "application/json")
	openResp, _ := client.Do(openReq)
	openResp.Body.Close()
	if openResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop library open failed: %d", openResp.StatusCode)
	}
	remOpenReq, _ := http.NewRequest(http.MethodPost, ts.URL+openPath, nil)
	remOpenReq.Header.Set("Content-Type", "application/json")
	remOpenReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remOpenReq.AddCookie(remoteCookie)
	remOpenResp, _ := client.Do(remOpenReq)
	remOpenResp.Body.Close()
	if remOpenResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote library open must return 403, got %d", remOpenResp.StatusCode)
	}

	// 8. Person photo route strips disallowed query params (keeps only v and size=64|256)
	photoURL := ts.URL + "/api/next/people/" + strings.Repeat("a", 32) + "/photo?v=3&size=256&evil=1"
	remPhotoReq, _ := http.NewRequest(http.MethodGet, photoURL, nil)
	remPhotoReq.AddCookie(remoteCookie)
	remPhotoReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remPhotoResp, _ := client.Do(remPhotoReq)
	photoBytes, _ := io.ReadAll(remPhotoResp.Body)
	remPhotoResp.Body.Close()
	if remPhotoResp.StatusCode != http.StatusOK || string(photoBytes) != "PNGDATA" {
		t.Fatalf("remote person photo failed: %d %q", remPhotoResp.StatusCode, string(photoBytes))
	}
	mu.Lock()
	pq := lastPhotoQuery
	launchedCount := len(launchedCmds)
	mu.Unlock()
	if strings.Contains(pq, "evil") || !strings.Contains(pq, "size=256") || !strings.Contains(pq, "v=3") {
		t.Fatalf("unexpected forwarded photo query: %q", pq)
	}
	if launchedCount != 2 {
		t.Fatalf("expected 2 detached opener launches (reveal + open), got %d", launchedCount)
	}
}

func TestDesktopSettingsStorageResultOpenAndUIPreference(t *testing.T) {
	t.Parallel()
	wsDir := t.TempDir()
	bundleDir := t.TempDir()
	appSupportDir := t.TempDir()
	extraRoot := t.TempDir()
	extraRootCanon, _ := filepath.EvalSymlinks(extraRoot)

	cfgPath := filepath.Join(wsDir, "config.toml")
	appSettingsPath := filepath.Join(appSupportDir, "settings.json")
	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("test-password-123")
	if err := auth.WriteRemoteAccessConfig(cfgPath, true, hash); err != nil {
		t.Fatal(err)
	}

	// Populate files for storage summary.
	_ = os.WriteFile(filepath.Join(wsDir, "data.bin"), make([]byte, 4096), 0o644)
	_ = os.WriteFile(filepath.Join(appSupportDir, "meta.bin"), make([]byte, 1024), 0o644)
	resultFile := filepath.Join(bundleDir, "report.html")
	_ = os.WriteFile(resultFile, []byte("ok"), 0o644)

	var (
		mu           sync.Mutex
		launchedCmds []opener.Command
	)
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		ConfigFilePath:      cfgPath,
		WorkspaceDir:        wsDir,
		BundleRoot:          bundleDir,
		AppSupportDir:       appSupportDir,
		AppSettingsFilePath: appSettingsPath,
		AppVersion:          "0.12.0",
		CLIVersion:          "0.12.0",
		PasswordCrypto:      &fastCrypto,
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			mu.Lock()
			launchedCmds = append(launchedCmds, cmd)
			mu.Unlock()
			return nil
		},
		ToolsInventoryProvider: func(_ context.Context, _ bool) (map[string]any, error) {
			return map[string]any{
				"status": "ok",
				"tools":  []any{map[string]any{"name": "samtools", "status": "installed"}},
			}, nil
		},
		StorageClassifier: func(_ context.Context, paths []string) ([]string, error) {
			out := make([]string, len(paths))
			for i := range paths {
				out[i] = "cloud"
			}
			return out, nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := ts.Client()
	remoteCookie := makeRemoteSessionCookie(t, ts, client)

	// 1. POST /api/result/open: unauthorized -> 403; authorized -> 200 via detached opener; remote -> 403
	resp, _ := doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": resultFile}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("unauthorized /api/result/open must return 403, got %d", resp.StatusCode)
	}
	srv.RememberResultPaths(bundleDir, "report.html")
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": "report.html", "reveal": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("authorized /api/result/open failed: %d", resp.StatusCode)
	}
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/open-bundle-workspace", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("/api/open-bundle-workspace failed: %d", resp.StatusCode)
	}

	// 2. POST /api/next/settings: desktop vs remote sanitized payload
	resp, body := doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("desktop settings failed: %d %s", resp.StatusCode, string(body))
	}
	var settingsResp struct {
		Path         string   `json:"path"`
		Target       string   `json:"target"`
		AllowedRoots []string `json:"allowedRoots"`
		Remote       bool     `json:"remote"`
	}
	if err := json.Unmarshal(body, &settingsResp); err != nil || settingsResp.Path != cfgPath || settingsResp.Remote {
		t.Fatalf("unexpected desktop settings response: %s", string(body))
	}

	remReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/next/settings", strings.NewReader(`{}`))
	remReq.Header.Set("Content-Type", "application/json")
	remReq.Header.Set("X-Forwarded-For", "10.0.0.5")
	remReq.AddCookie(remoteCookie)
	remResp, _ := client.Do(remReq)
	remBody, _ := io.ReadAll(remResp.Body)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusOK || !strings.Contains(string(remBody), `"remote":true`) || strings.Contains(string(remBody), wsDir) {
		t.Fatalf("remote settings must be sanitized without local paths: %d %s", remResp.StatusCode, string(remBody))
	}

	// 3. POST /api/next/settings/save: saves editable settings AND preserves [remote_access]!
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsResp.Path,
		"target": settingsResp.Target,
		"values": map[string]any{
			"keep_awake":     true,
			"working_copies": "always",
		},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"keep_awake":true`) || !strings.Contains(string(body), `"working_copies":"always"`) {
		t.Fatalf("settings save failed: %d %s", resp.StatusCode, string(body))
	}
	if strings.Contains(string(body), `"allow_removals"`) || strings.Contains(string(body), `"removalsRestartRequired"`) {
		t.Fatalf("#2652: settings save must not expose removed allow_removals toggle or restart notice: %s", string(body))
	}
	// Verify [remote_access] survived intact!
	rc, err := auth.ReadRemoteAccessConfig(cfgPath)
	if err != nil || !rc.Enabled || rc.PasswordHash != hash {
		t.Fatalf("[remote_access] corrupted after settings save: %+v err=%v", rc, err)
	}
	// Invalid setting key (including removed allow_removals toggle, #2652) -> 400
	type saveSettingsReq struct {
		Path   string `json:"path"`
		Target string `json:"target"`
		Values any    `json:"values"`
	}
	type evilSetting struct {
		EvilKey string `json:"evil_key"`
	}
	type removedRemovalsSetting struct {
		AllowRemovals bool `json:"allow_removals"`
	}
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", saveSettingsReq{
		Path:   settingsResp.Path,
		Target: settingsResp.Target,
		Values: evilSetting{EvilKey: "nope"},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("invalid setting key must return 400, got %d", resp.StatusCode)
	}
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", saveSettingsReq{
		Path:   settingsResp.Path,
		Target: settingsResp.Target,
		Values: removedRemovalsSetting{AllowRemovals: true},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("#2652: removed allow_removals setting must return 400, got %d", resp.StatusCode)
	}

	// 4. POST /api/next/settings/allowed-roots: add, reject stale expected, reject root /, remove
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":                   settingsResp.Path,
		"target":                 settingsResp.Target,
		"action":                 "add",
		"expected":               []string{},
		"folder":                 extraRoot,
		"confirmedCanonicalPath": extraRootCanon,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	var rootsResult struct {
		AllowedRoots []string `json:"allowedRoots"`
	}
	if err := json.Unmarshal(body, &rootsResult); err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK || len(rootsResult.AllowedRoots) != 1 || rootsResult.AllowedRoots[0] != extraRootCanon {
		t.Fatalf("allowed-roots add failed: %d %s", resp.StatusCode, string(body))
	}
	// Stale expected -> 409
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":                   settingsResp.Path,
		"target":                 settingsResp.Target,
		"action":                 "add",
		"expected":               []string{},
		"folder":                 extraRoot,
		"confirmedCanonicalPath": extraRootCanon,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("stale expected allowed-roots must return 409, got %d", resp.StatusCode)
	}
	// Remove works
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":     settingsResp.Path,
		"target":   settingsResp.Target,
		"action":   "remove",
		"expected": []string{extraRootCanon},
		"folder":   extraRootCanon,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if err := json.Unmarshal(body, &rootsResult); err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK || len(rootsResult.AllowedRoots) != 0 {
		t.Fatalf("allowed-roots remove failed: %d %s", resp.StatusCode, string(body))
	}

	// 5. POST /api/next/tools enriches with classic.ToolsProvenance when diagnostics=true
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/tools", map[string]any{"diagnostics": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "htslib.org") {
		t.Fatalf("next tools diagnostics provenance failed: %d %s", resp.StatusCode, string(body))
	}

	// 6. POST /api/ui-preference persists and validates
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/ui-preference", map[string]any{"ui": "next"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("ui-preference save failed: %d", resp.StatusCode)
	}
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/ui-preference", map[string]any{"ui": "invalid"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("invalid ui-preference must return 400, got %d", resp.StatusCode)
	}

	// 7. POST /api/storage/summary & /api/next/settings/storage
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/storage/summary", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("storage summary failed: %d %s", resp.StatusCode, string(body))
	}
	var sumResp storageSummaryResponse
	if err := json.Unmarshal(body, &sumResp); err != nil || sumResp.Workspace.Bytes < 4096 || sumResp.AppData.Bytes < 1024 {
		t.Fatalf("unexpected storage summary: %+v", sumResp)
	}

	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/storage", map[string]any{"usage": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"workspace":`) {
		t.Fatalf("next storage usage failed: %d %s", resp.StatusCode, string(body))
	}
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/storage", map[string]any{"candidate": extraRoot}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"candidate":"cloud"`) {
		t.Fatalf("next storage classify failed: %d %s", resp.StatusCode, string(body))
	}
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/storage", map[string]any{"candidate": "relative/path"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("relative storage candidate must return 400, got %d", resp.StatusCode)
	}

	// Verify detached opener launches ran cleanly.
	mu.Lock()
	if len(launchedCmds) != 2 {
		t.Fatalf("expected 2 detached opener launches, got %d", len(launchedCmds))
	}
	mu.Unlock()
}
