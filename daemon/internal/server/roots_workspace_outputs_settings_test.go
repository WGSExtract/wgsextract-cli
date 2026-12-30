package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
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
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

func testServerPort(ts *httptest.Server) int {
	return ts.Listener.Addr().(*net.TCPAddr).Port
}

// P0 #1: Replacing an allowed root itself with a symlink (or swapping a pinned ViewerAllowedRoots
// directory) must NEVER widen file access to the symlink's target.
func TestReplacedAllowedRootSymlinkRefused(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX symlink replacement test")
	}
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	allowedRoot := filepath.Join(base, "allowed")
	outsideDir := filepath.Join(base, "outside")
	if err := os.MkdirAll(allowedRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outsideDir, 0o755); err != nil {
		t.Fatal(err)
	}
	origFile := filepath.Join(allowedRoot, "report.txt")
	outsideFile := filepath.Join(outsideDir, "report.txt")
	payload := []byte("same-length-data")
	if err := os.WriteFile(origFile, payload, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(outsideFile, []byte("SECRET-OUTSIDE!!"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Match mtime and size identically so only root confinement protects against replacement.
	origStat, _ := os.Stat(origFile)
	_ = os.Chtimes(outsideFile, origStat.ModTime(), origStat.ModTime())

	mtimeStr := origStat.ModTime().UTC().Format(time.RFC3339Nano)
	size := origStat.Size()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{allowedRoot}})
		case "/v1/jobs/job-root":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-root",
				"op":     "report/make",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           origFile,
						"canonical_path": origFile,
						"exists":         true,
						"size_bytes":     size,
						"mtime":          mtimeStr,
					}},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      "up-token",
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{allowedRoot},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// Before replacement: viewer-file, outputs, and file download all succeed.
	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(origFile), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || string(body) != string(payload) {
		t.Fatalf("pre-replace viewer-file failed: %d %q", resp.StatusCode, string(body))
	}
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-root/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("pre-replace outputs failed: %d %s", resp.StatusCode, string(body))
	}
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
			State   string `json:"state"`
		} `json:"files"`
	}
	_ = json.Unmarshal(body, &outDoc)
	if len(outDoc.Files) != 1 || outDoc.Files[0].State != "available" {
		t.Fatalf("expected available output before replacement, got: %s", string(body))
	}
	receipt := outDoc.Files[0].Receipt

	// Replace allowedRoot itself with a symlink to outsideDir!
	// Move the original directory aside (instead of unlinking it) so its inode stays
	// allocated and step 4's freshly created replacement directory cannot reuse it on ext4/tmpfs.
	if err := os.Rename(allowedRoot, filepath.Join(base, "allowed-old")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideDir, allowedRoot); err != nil {
		t.Fatal(err)
	}

	// 1. /v1/viewer-file MUST refuse with 403 (never read outsideFile).
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(origFile), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("viewer-file on replaced root symlink must return 403, got %d body=%q", resp.StatusCode, string(body))
	}
	// 2. /api/next/jobs/{id}/outputs MUST mark state "denied".
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-root/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("outputs after replace failed: %d %s", resp.StatusCode, string(body))
	}
	_ = json.Unmarshal(body, &outDoc)
	if len(outDoc.Files) != 1 || outDoc.Files[0].State != "denied" {
		t.Fatalf("expected denied state after root replacement, got: %s", string(body))
	}
	// 3. /api/next/files/jobs/{id}/{receipt}/download MUST refuse with 403.
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/files/jobs/job-root/"+receipt+"/download", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("file download on replaced root symlink must return 403, got %d body=%q", resp.StatusCode, string(body))
	}

	// 4. Replacing pinned ViewerAllowedRoots with a brand-new real directory (not even a symlink) must ALSO be refused!
	_ = os.Remove(allowedRoot)
	if err := os.MkdirAll(allowedRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(origFile, []byte("SWAPPED-DIR-DATA"), 0o600); err != nil {
		t.Fatal(err)
	}
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(origFile), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("viewer-file on swapped pinned root directory must return 403, got %d body=%q", resp.StatusCode, string(body))
	}
}

type chunkHookWriter struct {
	header      http.Header
	status      int
	chunks      int
	bytes       int64
	afterChunk1 func()
}

func (w *chunkHookWriter) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}
func (w *chunkHookWriter) WriteHeader(code int) { w.status = code }
func (w *chunkHookWriter) Write(p []byte) (int, error) {
	w.chunks++
	w.bytes += int64(len(p))
	if w.chunks == 1 && w.afterChunk1 != nil {
		w.afterChunk1()
	}
	return len(p), nil
}

// P0 #2: Revoking a remote session must abort an active artifact download after chunk 1.
func TestRemoteSessionRevocationAbortsActiveDownloadAfterChunk1(t *testing.T) {
	t.Parallel()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	bigSize := int(viewerChunkBytes + 1) // One full chunk and a remaining byte.
	bigData := bytes.Repeat([]byte("A"), bigSize)
	artifactPath := filepath.Join(root, "genome.bin")
	if err := os.WriteFile(artifactPath, bigData, 0o600); err != nil {
		t.Fatal(err)
	}
	info, _ := os.Stat(artifactPath)
	mtimeStr := info.ModTime().UTC().Format(time.RFC3339Nano)
	fileSize := info.Size()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{root}})
		case "/v1/jobs/job-dl":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-dl",
				"op":     "reads/index",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           artifactPath,
						"canonical_path": artifactPath,
						"exists":         true,
						"size_bytes":     fileSize,
						"mtime":          mtimeStr,
					}},
				},
			})
		case "/v1/library":
			_ = json.NewEncoder(w).Encode(map[string]any{"people": []any{}, "unassigned": []any{}})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	fastCrypto := fastTestPasswordCrypto()
	hash, _ := fastCrypto.HashPassword("secret-pass-123")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      "up-token",
		RemotePasswordHash: hash,
		PasswordCrypto:     &fastCrypto,
		ListenPort:         18080,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// Log in as a remote client to obtain wgse_session cookie.
	loginReq := httptest.NewRequest(http.MethodPost, "/api/remote-access/login", strings.NewReader(`{"password":"secret-pass-123"}`))
	loginReq.Host = "127.0.0.1:18080"
	loginReq.RemoteAddr = "127.0.0.1:54321"
	loginReq.Header.Set("Content-Type", "application/json")
	loginReq.Header.Set("X-Forwarded-For", "10.0.0.9")
	loginRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(loginRec, loginReq)
	if loginRec.Code != http.StatusOK {
		t.Fatalf("remote login failed: %d %s", loginRec.Code, loginRec.Body.String())
	}
	var sessionCookie *http.Cookie
	for _, c := range loginRec.Result().Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c
		}
	}
	if sessionCookie == nil {
		t.Fatal("missing remote session cookie")
	}

	// Obtain receipt via outputs route.
	outReq := httptest.NewRequest(http.MethodGet, "/api/next/jobs/job-dl/outputs", nil)
	outReq.Host = "127.0.0.1:18080"
	outReq.RemoteAddr = "127.0.0.1:54321"
	outReq.Header.Set("X-Forwarded-For", "10.0.0.9")
	outReq.AddCookie(sessionCookie)
	outRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(outRec, outReq)
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
		} `json:"files"`
	}
	_ = json.Unmarshal(outRec.Body.Bytes(), &outDoc)
	if len(outDoc.Files) != 1 {
		t.Fatalf("expected 1 output, got: %s", outRec.Body.String())
	}
	dlPath := "/api/next/files/jobs/job-dl/" + outDoc.Files[0].Receipt + "/download"

	// Revoke all remote sessions IMMEDIATELY after chunk 1 is written!
	cw := &chunkHookWriter{
		afterChunk1: func() {
			revReq := httptest.NewRequest(http.MethodPost, "/api/remote-access/sessions/revoke", strings.NewReader(`{"all":true}`))
			revReq.Host = "127.0.0.1:18080"
			revReq.RemoteAddr = "127.0.0.1:54322"
			revReq.Header.Set("Content-Type", "application/json")
			revReq.Header.Set(auth.APITokenHeader, testDesktopToken)
			revRec := httptest.NewRecorder()
			srv.Handler().ServeHTTP(revRec, revReq)
			if revRec.Code != http.StatusOK {
				t.Errorf("revoke failed: %d %s", revRec.Code, revRec.Body.String())
			}
		},
	}

	dlReq := httptest.NewRequest(http.MethodGet, dlPath, nil)
	dlReq.Host = "127.0.0.1:18080"
	dlReq.RemoteAddr = "127.0.0.1:54321"
	dlReq.Header.Set("X-Forwarded-For", "10.0.0.9")
	dlReq.AddCookie(sessionCookie)

	aborted := false
	func() {
		defer func() {
			if rec := recover(); rec != nil {
				if rec == http.ErrAbortHandler {
					aborted = true
				} else {
					panic(rec)
				}
			}
		}()
		srv.Handler().ServeHTTP(cw, dlReq)
	}()

	if !aborted {
		t.Fatalf("expected active download to abort with http.ErrAbortHandler after revocation (chunks=%d, bytes=%d/%d)", cw.chunks, cw.bytes, fileSize)
	}
	if cw.chunks != 1 || cw.bytes != viewerChunkBytes {
		t.Fatalf("expected download to stop immediately after chunk 1 (%d bytes), got chunks=%d bytes=%d", viewerChunkBytes, cw.chunks, cw.bytes)
	}
}

// P0 #3: Removing a folder in Settings must apply/defer/fail the job-server restart contract
// and never report a removal as active before the running server's effective roots change.
func TestAllowedRootsRemovalRestartContract(t *testing.T) {
	t.Parallel()
	wsDir, _ := filepath.EvalSymlinks(t.TempDir())
	rootA, _ := filepath.EvalSymlinks(t.TempDir())
	rootB, _ := filepath.EvalSymlinks(t.TempDir())
	fileA := filepath.Join(rootA, "secret.txt")
	if err := os.WriteFile(fileA, []byte("root-a-data"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfgPath := filepath.Join(wsDir, "config.toml")
	if err := writeConfigTOMLDocAtomically(cfgPath, map[string]any{
		"server_allowed_paths": []string{rootA, rootB},
	}); err != nil {
		t.Fatal(err)
	}
	cfgTarget, _ := auth.RealPathAllowingMissing(cfgPath)

	// Helper upstream factory serving allowed_paths from config.toml at startup time.
	var (
		busyFlag   atomic.Bool
		stopFail   atomic.Bool
		startFail  atomic.Bool
		restartSeq atomic.Int32
	)

	makeUpstream := func(tok string, roots []string) *httptest.Server {
		pinnedRoots := append([]string(nil), roots...)
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer "+tok {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.Path {
			case "/v1":
				_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": pinnedRoots})
			case "/v1/jobs":
				jobs := []map[string]any{}
				if busyFlag.Load() {
					jobs = append(jobs, map[string]any{"id": "j1", "status": "running"})
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"jobs": jobs})
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}))
	}

	var spawned []*httptest.Server
	defer func() {
		for _, s := range spawned {
			s.Close()
		}
	}()

	up1 := makeUpstream("tok-1", []string{rootA, rootB})
	spawned = append(spawned, up1)
	up1URL, _ := url.Parse(up1.URL)

	// Part 1: Externally-managed server (no JobServerLifecycle) -> removing rootA MUST report rootsRestartRequired: true.
	srvNoLife, err := New(Config{
		APIToken:       testDesktopToken,
		UpstreamURL:    up1URL,
		UpstreamToken:  "tok-1",
		ConfigFilePath: cfgPath,
		WorkspaceDir:   wsDir,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srvNoLife.Close()
	tsNoLife := httptest.NewServer(srvNoLife.Handler())
	defer tsNoLife.Close()
	srvNoLife.SetListenPort(testServerPort(tsNoLife))

	resp, body := doRawJSON(t, tsNoLife.Client(), http.MethodPost, tsNoLife.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":     cfgPath,
		"target":   cfgTarget,
		"action":   "remove",
		"expected": []string{rootA, rootB},
		"folder":   rootA,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("remove without lifecycle failed: %d %s", resp.StatusCode, string(body))
	}
	var permResp struct {
		AllowedRoots         []string `json:"allowedRoots"`
		RootsRestartRequired bool     `json:"rootsRestartRequired"`
		RootsRestartFailed   bool     `json:"rootsRestartFailed"`
	}
	_ = json.Unmarshal(body, &permResp)
	if !permResp.RootsRestartRequired {
		t.Fatalf("expected rootsRestartRequired=true when daemon cannot restart running server, got: %s", string(body))
	}

	// Restore config.toml for lifecycle tests.
	if err := writeConfigTOMLDocAtomically(cfgPath, map[string]any{
		"server_allowed_paths": []string{rootA, rootB},
	}); err != nil {
		t.Fatal(err)
	}

	// Part 2: Managed JobServerLifecycle testing deferred (busy) -> failed -> apply recovery -> revoked access!
	initialDestructive := false
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        up1URL,
		UpstreamToken:      "tok-1",
		ConfigFilePath:     cfgPath,
		WorkspaceDir:       wsDir,
		ViewerFilesEnabled: true,
		JobServerLifecycle: &JobServerLifecycle{
			ActiveDestructiveAllowed: &initialDestructive,
			Stop: func(_ context.Context) error {
				if stopFail.Load() {
					return errors.New("stop failed")
				}
				return nil
			},
			Start: func(_ context.Context) (*url.URL, string, bool, error) {
				if startFail.Load() {
					return nil, "", false, errors.New("start failed")
				}
				doc, rerr := readConfigTOMLDoc(cfgTarget)
				if rerr != nil {
					return nil, "", false, rerr
				}
				nextRoots := extractAllowedRoots(doc)
				n := restartSeq.Add(1)
				tok := "tok-restarted-" + string(rune('0'+n))
				up := makeUpstream(tok, nextRoots)
				spawned = append(spawned, up)
				u, _ := url.Parse(up.URL)
				return u, tok, true, nil
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// Pre-check: fileA is readable via /v1/viewer-file (uses /v1 allowed_paths).
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(fileA), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected fileA readable before removal, got %d", resp.StatusCode)
	}

	// 2a. Remove rootA while a job is running -> DEFERRED (rootsRestartRequired: true).
	busyFlag.Store(true)
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":     cfgPath,
		"target":   cfgTarget,
		"action":   "remove",
		"expected": []string{rootA, rootB},
		"folder":   rootA,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("busy remove failed: %d %s", resp.StatusCode, string(body))
	}
	_ = json.Unmarshal(body, &permResp)
	if !permResp.RootsRestartRequired || permResp.RootsRestartFailed {
		t.Fatalf("expected deferred restart while job busy, got: %s", string(body))
	}
	if restartSeq.Load() != 0 {
		t.Fatalf("must not restart server while job is running")
	}

	// 2b. Job finishes, Start fails during apply -> FAILED (rootsRestartRequired: true, rootsRestartFailed: true).
	busyFlag.Store(false)
	startFail.Store(true)
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":   cfgPath,
		"target": cfgTarget,
		"action": "apply",
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("failed apply returned non-200: %d %s", resp.StatusCode, string(body))
	}
	permResp = struct {
		AllowedRoots         []string `json:"allowedRoots"`
		RootsRestartRequired bool     `json:"rootsRestartRequired"`
		RootsRestartFailed   bool     `json:"rootsRestartFailed"`
	}{}
	_ = json.Unmarshal(body, &permResp)
	if !permResp.RootsRestartRequired || !permResp.RootsRestartFailed {
		t.Fatalf("expected rootsRestartRequired=true & rootsRestartFailed=true, got: %s", string(body))
	}

	// 2c. Start recovers on retry action:"apply" -> APPLIED (rootsRestartRequired: false) AND fileA is now 403!
	startFail.Store(false)
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":   cfgPath,
		"target": cfgTarget,
		"action": "apply",
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("recovery apply failed: %d %s", resp.StatusCode, string(body))
	}
	permResp = struct {
		AllowedRoots         []string `json:"allowedRoots"`
		RootsRestartRequired bool     `json:"rootsRestartRequired"`
		RootsRestartFailed   bool     `json:"rootsRestartFailed"`
	}{}
	_ = json.Unmarshal(body, &permResp)
	if permResp.RootsRestartRequired || permResp.RootsRestartFailed {
		t.Fatalf("expected clean applied state after retry, got: %s", string(body))
	}
	if restartSeq.Load() != 1 {
		t.Fatalf("expected 1 successful restart, got %d", restartSeq.Load())
	}

	// File in removed rootA MUST now be denied immediately!
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(fileA), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("file in removed rootA must return 403 after restart, got %d %s", resp.StatusCode, string(body))
	}
}

// P1 #4: Online-only (evicted) job outputs must fail closed with 409 before opening data,
// native launch, save, or streaming.
func TestOnlineOnlyJobOutputBlockedBeforeOpenOrLaunch(t *testing.T) {
	t.Parallel()
	root, _ := filepath.EvalSymlinks(t.TempDir())
	evictedFile := filepath.Join(root, "evicted.html")
	if err := os.WriteFile(evictedFile, []byte("<html>evicted</html>"), 0o600); err != nil {
		t.Fatal(err)
	}
	info, _ := os.Stat(evictedFile)
	mtimeStr := info.ModTime().UTC().Format(time.RFC3339Nano)
	fileSize := info.Size()

	var libOnlineOnly atomic.Bool
	var platformOnlineOnly atomic.Bool
	var platformErr atomic.Bool
	var launched atomic.Int32

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{root}})
		case "/v1/jobs/job-evict":
			// Receipt claims exists=true with NO online_only field (evicted after job ran).
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-evict",
				"op":     "report/make",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           evictedFile,
						"canonical_path": evictedFile,
						"exists":         true,
						"size_bytes":     fileSize,
						"mtime":          mtimeStr,
					}},
				},
			})
		case "/v1/library":
			status := "ready"
			if libOnlineOnly.Load() {
				status = "online_only"
			}
			sum := sha256.Sum256([]byte(evictedFile))
			_ = json.NewEncoder(w).Encode(map[string]any{
				"people":     []any{},
				"unassigned": []any{},
				"unlisted": []map[string]any{{
					"id":       hex.EncodeToString(sum[:]),
					"name":     "evicted.html",
					"location": evictedFile,
					"status":   status,
				}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "up-token",
		OpenerLauncher: func(_ context.Context, _ opener.Command, _ opener.Options) error {
			launched.Add(1)
			return nil
		},
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			if platformErr.Load() {
				return false, errors.New("probe failed")
			}
			return platformOnlineOnly.Load(), nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-evict/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
		} `json:"files"`
	}
	_ = json.Unmarshal(body, &outDoc)
	if resp.StatusCode != http.StatusOK || len(outDoc.Files) != 1 {
		t.Fatalf("outputs failed: %d %s", resp.StatusCode, string(body))
	}
	receipt := outDoc.Files[0].Receipt
	basePath := "/api/next/files/jobs/job-evict/" + receipt

	checkAllBlocked := func(label string) {
		t.Helper()
		for _, tc := range []struct {
			method string
			path   string
		}{
			{http.MethodPost, basePath + "/open"},
			{http.MethodPost, basePath + "/reveal"},
			{http.MethodPost, basePath + "/save"},
			{http.MethodGet, basePath + "/view"},
			{http.MethodGet, basePath + "/download"},
			{http.MethodPost, "/api/next/jobs/job-evict/outputs/" + receipt + "/reveal"},
		} {
			req, _ := http.NewRequest(tc.method, ts.URL+tc.path, nil)
			req.Header.Set(auth.APITokenHeader, testDesktopToken)
			if tc.method == http.MethodPost {
				req.Header.Set("Content-Type", "application/json")
			}
			r, err := client.Do(req)
			if err != nil {
				t.Fatalf("%s %s %s: %v", label, tc.method, tc.path, err)
			}
			b, _ := io.ReadAll(r.Body)
			r.Body.Close()
			if r.StatusCode != http.StatusConflict || !strings.Contains(string(b), "file_online_only") {
				t.Fatalf("%s %s %s: expected 409 file_online_only, got %d %s", label, tc.method, tc.path, r.StatusCode, string(b))
			}
		}
		if launched.Load() != 0 {
			t.Fatalf("%s: opener must never be launched for online-only output (launched=%d)", label, launched.Load())
		}
	}

	// Case 1: Evicted via platform metadata check.
	platformOnlineOnly.Store(true)
	checkAllBlocked("platform-evicted")

	// Case 2: Evicted via library unlisted online_only status (even if platform returns false).
	platformOnlineOnly.Store(false)
	libOnlineOnly.Store(true)
	checkAllBlocked("library-evicted")

	// Case 3: Platform check errors -> fails closed with 409.
	libOnlineOnly.Store(false)
	platformErr.Store(true)
	checkAllBlocked("platform-error-fail-closed")
}

// P1 #7: Workspace swaps between validation/authorization and dispatch must fail closed
// and never start a job or forward a log ticket to the replacement server.
func TestWorkspaceSwapSeparatesAuthFromDispatch(t *testing.T) {
	t.Parallel()
	var (
		srv             *Server
		replacementHits atomic.Int32
		swapOnPlanRead  atomic.Bool
	)
	replacementUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		replacementHits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		_ = json.NewEncoder(w).Encode(map[string]any{"id": "wrong-server-job"})
	}))
	defer replacementUp.Close()
	repURL, _ := url.Parse(replacementUp.URL)

	planHash := strings.Repeat("b", 64)
	origUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-off/rerun":
			if swapOnPlanRead.Load() {
				// Simulate a workspace swap happening right between plan validation and POST dispatch!
				_, _ = srv.UpdateWorkspace(repURL, "tok-rep", false)
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"kind": "offline"})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-dl/rerun":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"kind":           "public-download",
				"download_bytes": nil,
				"plan":           planHash,
				"origins":        []string{"https://example.org"},
				"files":          []string{"ref.fa"},
				"folders":        []string{"/refs"},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer origUp.Close()
	origURL, _ := url.Parse(origUp.URL)

	var err error
	srv, err = New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   origURL,
		UpstreamToken: "tok-orig",
		EffectiveNetworkMode: func() string {
			return "full"
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// 1. Offline rerun with workspace swap between plan read and POST dispatch -> 409, zero hits on replacement!
	swapOnPlanRead.Store(true)
	resp, body := doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job-off/rerun", map[string]any{"resume": false}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 when workspace swapped before offline dispatch, got %d %s", resp.StatusCode, string(body))
	}
	if replacementHits.Load() != 0 {
		t.Fatalf("offline rerun must NOT dispatch to replacement server (hits=%d)", replacementHits.Load())
	}

	// 2. Approval ticket issued on one generation must NOT authorize dispatch on a newer generation!
	swapOnPlanRead.Store(false)
	_, _ = srv.UpdateWorkspace(origURL, "tok-gen-a", false)
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job-dl/rerun", map[string]any{"resume": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 consent challenge, got %d %s", resp.StatusCode, string(body))
	}
	var consentResp struct {
		Consent struct {
			Approval string `json:"approval"`
		} `json:"consent"`
	}
	_ = json.Unmarshal(body, &consentResp)
	ticketGenA := consentResp.Consent.Approval
	if ticketGenA == "" {
		t.Fatalf("missing approval ticket: %s", string(body))
	}

	// Swap workspace to a new generation (even pointing back at origUp with a new token).
	_, _ = srv.UpdateWorkspace(origURL, "tok-gen-b", false)
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job-dl/rerun", map[string]any{
		"resume":   true,
		"approval": ticketGenA,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	// Old generation ticket must NOT dispatch (must re-challenge with 409).
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("approval ticket from previous generation must be rejected (409), got %d %s", resp.StatusCode, string(body))
	}
}

// P1 #8: Network mode check and approved download POST must be serialized with settings writes.
func TestRerunNetworkModeSerializedWithSettingsWrite(t *testing.T) {
	t.Parallel()
	appDir := t.TempDir()
	appSettings := filepath.Join(appDir, "settings.json")
	if err := os.WriteFile(appSettings, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	planHash := strings.Repeat("c", 64)
	var postCount atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-net/rerun" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"kind":           "public-download",
				"download_bytes": nil,
				"plan":           planHash,
				"origins":        []string{"https://example.org"},
				"files":          []string{"panel.vcf.gz"},
				"folders":        []string{"/refs"},
			})
			return
		}
		if r.Method == http.MethodPost && r.URL.Path == "/v1/jobs/job-net/rerun" {
			postCount.Add(1)
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "started"})
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		UpstreamURL:         upURL,
		UpstreamToken:       "up-token",
		AppSettingsFilePath: appSettings,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// Step 1: Obtain approval while networkMode is "full".
	resp, body := doRawJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/job-net/rerun", map[string]any{"resume": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 consent challenge, got %d %s", resp.StatusCode, string(body))
	}
	var consentResp struct {
		Consent struct {
			Approval string `json:"approval"`
		} `json:"consent"`
	}
	_ = json.Unmarshal(body, &consentResp)

	// Step 2: Hold the shared settings file lock, switch networkMode to "off" while the rerun POST waits for the lock.
	lockHeld := make(chan struct{})
	releaseLock := make(chan struct{})
	releaseSettingsLock := sync.OnceFunc(func() { close(releaseLock) })
	defer releaseSettingsLock()
	writeDone := make(chan error, 1)
	go func() {
		writeDone <- auth.WithSettingsFileLock(appSettings, func(target string) error {
			close(lockHeld)
			<-releaseLock
			return writeFileAtomic(target, []byte(`{"networkConsent":"accepted","networkMode":"off"}`+"\n"), 0o600)
		})
	}()
	select {
	case <-lockHeld:
	case err := <-writeDone:
		t.Fatalf("settings lock failed before entry: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("settings lock did not enter")
	}

	postRespCh := make(chan int, 1)
	postErrors := make(chan error, 1)
	go func() {
		status, _, err := parityRequest(http.MethodPost, ts.URL+"/v1/jobs/job-net/rerun", map[string]any{
			"resume":   true,
			"approval": consentResp.Consent.Approval,
		}, map[string]string{auth.APITokenHeader: testDesktopToken})
		if err != nil {
			postErrors <- err
			return
		}
		postRespCh <- status
	}()

	// Give the rerun goroutine time to block on the settings lock; it must NOT dispatch while lock is held.
	time.Sleep(80 * time.Millisecond)
	if postCount.Load() != 0 {
		t.Fatal("rerun POST bypassed the shared settings lock!")
	}
	releaseSettingsLock()
	select {
	case err := <-writeDone:
		if err != nil {
			t.Fatalf("settings lock write failed: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("settings lock writer did not finish")
	}
	var status int
	select {
	case status = <-postRespCh:
	case err := <-postErrors:
		t.Fatalf("rerun request: %v", err)
	case <-time.After(6 * time.Second):
		t.Fatal("rerun request did not finish")
	}
	if status != http.StatusForbidden {
		t.Fatalf("expected 403 job_network_blocked after mode switched to off under lock, got %d", status)
	}
	if postCount.Load() != 0 {
		t.Fatalf("download POST must not be dispatched after network mode changed to off (count=%d)", postCount.Load())
	}
}

// P1 #9: Failure to establish the dataless no-recall policy must fail closed
// rather than succeeding with a nil file handle or empty 200 response.
func TestDatalessPolicyFailureFailsClosed(t *testing.T) {
	root, _ := filepath.EvalSymlinks(t.TempDir())
	filePath := filepath.Join(root, "sample.txt")
	if err := os.WriteFile(filePath, []byte("hello-genome"), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{root},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))

	// Inject a failing thread policy hook that returns an error WITHOUT calling fn.
	restore := dataless.SetThreadPolicyHookForTest(func(_ int32, _ func() error) error {
		return errors.New("setiopolicy_np EPERM")
	})
	defer restore()

	f, _, _, oerr := openConfinedRegularFile(context.Background(), filePath, []string{root}, true, nil)
	if oerr == nil || f != nil {
		if f != nil {
			_ = f.Close()
		}
		t.Fatalf("expected openConfinedRegularFile to fail closed when WithoutRecall fails, got f=%v err=%v", f, oerr)
	}

	resp, body := doRawJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(filePath), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode == http.StatusOK {
		t.Fatalf("viewer-file must NEVER return 200 when no-recall policy fails (body=%q)", string(body))
	}
}

// P1 #10: Desktop Save As (native picker + browser fallback) and logs/{id}/(download|save) routes.
func TestDesktopSaveAsAndLogFileRoutes(t *testing.T) {
	t.Parallel()
	root, _ := filepath.EvalSymlinks(t.TempDir())
	saveDir, _ := filepath.EvalSymlinks(t.TempDir())
	artifactPath := filepath.Join(root, "result.txt")
	if err := os.WriteFile(artifactPath, []byte("result-content-123"), 0o600); err != nil {
		t.Fatal(err)
	}
	info, _ := os.Stat(artifactPath)
	mtimeStr := info.ModTime().UTC().Format(time.RFC3339Nano)
	fileSize := info.Size()
	rootIDSum := sha256.Sum256([]byte(root))
	rootID := hex.EncodeToString(rootIDSum[:])

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{root}})
		case "/v1/browse":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"entries": []any{}, "truncated": false})
		case "/v1/library":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"people": []any{}, "unassigned": []any{}})
		case "/v1/jobs/job-save":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-save",
				"op":     "report/make",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           artifactPath,
						"canonical_path": artifactPath,
						"exists":         true,
						"size_bytes":     fileSize,
						"mtime":          mtimeStr,
					}},
				},
			})
		case "/v1/jobs/job-save/log":
			if r.URL.Query().Get("raw") == "1" {
				w.Header().Set("Content-Type", "application/octet-stream")
				w.Header().Set("Accept-Ranges", "bytes")
				_, _ = w.Write([]byte("raw-log-line-1\nraw-log-line-2\n"))
				return
			}
			w.Header().Set("Content-Type", "text/plain")
			_, _ = w.Write([]byte("tail-log\n"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	// Fake Tauri native picker listener for kind=save.
	var pickerCancel atomic.Bool
	nativeDest := filepath.Join(saveDir, "picked-result.txt")
	pickerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(auth.APITokenHeader) != testDesktopToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if pickerCancel.Load() {
			_ = json.NewEncoder(w).Encode(map[string]any{"cancelled": true})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"path": nativeDest})
	}))
	defer pickerSrv.Close()
	pickerPort := testServerPort(pickerSrv)

	// 1. Native-picker server: POST .../save and POST .../logs/{id}/save + POST/GET .../logs/{id}/download
	srvNative, err := New(Config{
		APIToken:         testDesktopToken,
		UpstreamURL:      upURL,
		UpstreamToken:    "up-token",
		NativePickerPort: pickerPort,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srvNative.Close()
	tsNative := httptest.NewServer(srvNative.Handler())
	defer tsNative.Close()
	srvNative.SetListenPort(testServerPort(tsNative))
	client := tsNative.Client()

	// Get receipt.
	_, outBody := doRawJSON(t, client, http.MethodGet, tsNative.URL+"/api/next/jobs/job-save/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
		} `json:"files"`
	}
	_ = json.Unmarshal(outBody, &outDoc)
	receipt := outDoc.Files[0].Receipt

	// Native save artifact -> 200 {"ok":true} and file written!
	req, _ := http.NewRequest(http.MethodPost, tsNative.URL+"/api/next/files/jobs/job-save/"+receipt+"/save", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("native artifact save failed: %d %s", resp.StatusCode, string(b))
	}
	savedBytes, err := os.ReadFile(nativeDest)
	if err != nil || string(savedBytes) != "result-content-123" {
		t.Fatalf("saved artifact mismatch: err=%v content=%q", err, string(savedBytes))
	}

	// Native save cancelled -> 200 {"cancelled":true}.
	pickerCancel.Store(true)
	req, _ = http.NewRequest(http.MethodPost, tsNative.URL+"/api/next/files/logs/job-save/save", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Content-Type", "application/json")
	resp, _ = client.Do(req)
	b, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(b), `"cancelled":true`) {
		t.Fatalf("cancelled native log save failed: %d %s", resp.StatusCode, string(b))
	}

	// Native log save -> 200 {"ok":true} and raw log written!
	pickerCancel.Store(false)
	nativeDest = filepath.Join(saveDir, "saved-job.log")
	req, _ = http.NewRequest(http.MethodPost, tsNative.URL+"/api/next/files/logs/job-save/save", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Content-Type", "application/json")
	resp, _ = client.Do(req)
	b, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("native log save failed: %d %s", resp.StatusCode, string(b))
	}
	logSaved, err := os.ReadFile(nativeDest)
	if err != nil || string(logSaved) != "raw-log-line-1\nraw-log-line-2\n" {
		t.Fatalf("saved log mismatch: err=%v content=%q", err, string(logSaved))
	}

	// Desktop log download: POST issues wgse_file cookie -> top-level GET without X-GFC-Token succeeds!
	logDLPath := "/api/next/files/logs/job-save/download"
	req, _ = http.NewRequest(http.MethodPost, tsNative.URL+logDLPath, nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Content-Type", "application/json")
	resp, _ = client.Do(req)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST log download grant failed: %d", resp.StatusCode)
	}
	var logCookie *http.Cookie
	for _, c := range resp.Cookies() {
		if c.Name == fileNavigationCookieName {
			logCookie = c
		}
	}
	if logCookie == nil {
		t.Fatal("missing wgse_file cookie for log download")
	}
	navReq, _ := http.NewRequest(http.MethodGet, tsNative.URL+logDLPath, nil)
	navReq.AddCookie(logCookie)
	navResp, err := client.Do(navReq)
	if err != nil {
		t.Fatal(err)
	}
	navBytes, _ := io.ReadAll(navResp.Body)
	navResp.Body.Close()
	if navResp.StatusCode != http.StatusOK || string(navBytes) != "raw-log-line-1\nraw-log-line-2\n" {
		t.Fatalf("GET log download with cookie failed: %d %q", navResp.StatusCode, string(navBytes))
	}

	// 2. Browser Save As (no NativePickerPort): empty POST returns picker:"browse", body POST saves atomically and refuses overwrite!
	srvBrowser, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "up-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srvBrowser.Close()
	tsBrowser := httptest.NewServer(srvBrowser.Handler())
	defer tsBrowser.Close()
	srvBrowser.SetListenPort(testServerPort(tsBrowser))

	// Offer browse picker on empty POST.
	req, _ = http.NewRequest(http.MethodPost, tsBrowser.URL+"/api/next/files/jobs/job-save/"+receipt+"/save", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Set("Content-Type", "application/json")
	resp, _ = tsBrowser.Client().Do(req)
	b, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(b), `"picker":"browse"`) {
		t.Fatalf("expected browse picker offer, got %d %s", resp.StatusCode, string(b))
	}

	// Save to allowed folder via browser Save As.
	resp, b = doRawJSON(t, tsBrowser.Client(), http.MethodPost, tsBrowser.URL+"/api/next/files/jobs/job-save/"+receipt+"/save", map[string]any{
		"filename": "copy.txt",
		"folder":   map[string]any{"root": rootID, "path": ""},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("browser save failed: %d %s", resp.StatusCode, string(b))
	}
	if data, err := os.ReadFile(filepath.Join(root, "copy.txt")); err != nil || string(data) != "result-content-123" {
		t.Fatalf("browser saved file mismatch: err=%v data=%q", err, string(data))
	}

	// Second browser save to same existing path MUST return 409 save_destination_exists!
	resp, b = doRawJSON(t, tsBrowser.Client(), http.MethodPost, tsBrowser.URL+"/api/next/files/jobs/job-save/"+receipt+"/save", map[string]any{
		"filename": "copy.txt",
		"folder":   map[string]any{"root": rootID, "path": ""},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict || !strings.Contains(string(b), "save_destination_exists") {
		t.Fatalf("browser save overwrite must return 409 save_destination_exists, got %d %s", resp.StatusCode, string(b))
	}

	// Reserved Windows device filename MUST return 400!
	resp, _ = doRawJSON(t, tsBrowser.Client(), http.MethodPost, tsBrowser.URL+"/api/next/files/jobs/job-save/"+receipt+"/save", map[string]any{
		"filename": "NUL.txt",
		"folder":   map[string]any{"root": rootID, "path": ""},
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("reserved filename must return 400, got %d", resp.StatusCode)
	}
}

// P1 #11: /next-job-log/{id}/{ticket} must work on ordinary desktop browser navigation (no X-GFC-Token),
// while refusing remote/forwarded requests and tampered tickets.
func TestFullLogLinkWorksInOrdinaryBrowserNavigation(t *testing.T) {
	t.Parallel()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/jobs/job-nav/log" {
			w.Header().Set("Content-Type", "text/plain")
			_, _ = w.Write([]byte("full-log-body\n"))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "up-log-tok",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// Issuing the ticket still requires X-GFC-Token.
	resp, _ := doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-nav/log", nil, nil)
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("GET /api/next/jobs/job-nav/log without token must return 401, got %d", resp.StatusCode)
	}
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-nav/log", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/jobs/job-nav/log failed: %d", resp.StatusCode)
	}
	fullLogPath := resp.Header.Get("X-WGSE-Full-Log")
	if !strings.HasPrefix(fullLogPath, "/next-job-log/job-nav/") {
		t.Fatalf("unexpected X-WGSE-Full-Log: %q", fullLogPath)
	}

	// Ordinary browser GET without X-GFC-Token on direct loopback -> 200!
	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+fullLogPath, nil, nil)
	if resp.StatusCode != http.StatusOK || string(body) != "full-log-body\n" {
		t.Fatalf("ordinary browser GET %s failed: %d %q", fullLogPath, resp.StatusCode, string(body))
	}
	if !strings.Contains(resp.Header.Get("Content-Disposition"), "job-nav.log") {
		t.Fatalf("full log disposition = %q", resp.Header.Get("Content-Disposition"))
	}

	// Forwarded/remote request with valid ticket -> 403!
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+fullLogPath, nil, map[string]string{"X-Forwarded-For": "10.0.0.8"})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("forwarded GET %s must return 403, got %d", fullLogPath, resp.StatusCode)
	}

	// Tampered ticket on loopback -> 404!
	badTicketPath := "/next-job-log/job-nav/" + strings.Repeat("Z", 43)
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+badTicketPath, nil, nil)
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("tampered ticket must return 404, got %d", resp.StatusCode)
	}
}

// P1 #12: /api/result/open must authorize paths from trusted job responses and
// BundleRoot/.last-results/*.json without manual test RememberResultPaths calls.
func TestResultOpenPopulatedFromTrustedProductionSources(t *testing.T) {
	t.Parallel()
	bundleDir, _ := filepath.EvalSymlinks(t.TempDir())
	outDir, _ := filepath.EvalSymlinks(t.TempDir())
	jobOutputFile := filepath.Join(outDir, "from-job.html")
	docOutputFile := filepath.Join(bundleDir, "from-doc.html")
	ungrantedFile := filepath.Join(outDir, "secret.txt")
	for _, f := range []string{jobOutputFile, docOutputFile, ungrantedFile} {
		if err := os.WriteFile(f, []byte("ok"), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	// Write a trusted wgsextract.result/1 document at BundleRoot/.last-results/last.json.
	lastDir := filepath.Join(bundleDir, ".last-results")
	if err := os.MkdirAll(lastDir, 0o700); err != nil {
		t.Fatal(err)
	}
	docBytes, _ := json.Marshal(map[string]any{
		"schema":  "wgsextract.result/1",
		"status":  "ok",
		"outputs": []map[string]any{{"path": "from-doc.html"}},
	})
	if err := os.WriteFile(filepath.Join(lastDir, "last.json"), docBytes, 0o600); err != nil {
		t.Fatal(err)
	}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/v1/jobs/job-prod" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-prod",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{"path": jobOutputFile, "exists": true}},
				},
			})
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	var launched []opener.Command
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "up-token",
		BundleRoot:    bundleDir,
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			launched = append(launched, cmd)
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// 1. Before reading the job, jobOutputFile is NOT authorized (403).
	resp, _ := doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": jobOutputFile}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("unobserved job output must return 403, got %d", resp.StatusCode)
	}

	// 2. Reading the completed job via GET /api/next/jobs/job-prod populates ResultPaths automatically.
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-prod", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET job-prod failed: %d", resp.StatusCode)
	}
	resp, body := doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": jobOutputFile, "reveal": true}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/result/open for job output failed: %d %s", resp.StatusCode, string(body))
	}

	// 3. Trusted BundleRoot/.last-results/last.json authorizes docOutputFile automatically.
	resp, body = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": "from-doc.html"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/result/open for last.json output failed: %d %s", resp.StatusCode, string(body))
	}

	// 4. Arbitrary ungranted path is still refused (403).
	resp, _ = doRawJSON(t, client, http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": ungrantedFile}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("ungranted path must remain 403, got %d", resp.StatusCode)
	}
	if len(launched) != 2 {
		t.Fatalf("expected 2 authorized opener launches, got %d", len(launched))
	}
}

// P1 #14: Saving a UI preference must preserve malformed or non-object (e.g. `null`, `[]`)
// settings.json beside the new file and refuse IO-unreadable targets.
func TestAppSettingsPreservesUnreadableAndMalformedFiles(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name    string
		content string
	}{
		{"malformed_json", `{"movedWorkspace":"/mnt/bigdisk/ws", BROKEN`},
		{"json_null", `null`},
		{"json_array", `["not","an","object"]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			settingsPath := filepath.Join(dir, "settings.json")
			if err := os.WriteFile(settingsPath, []byte(tc.content), 0o600); err != nil {
				t.Fatal(err)
			}
			srv, err := New(Config{
				APIToken:            testDesktopToken,
				AppSettingsFilePath: settingsPath,
			})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			ts := httptest.NewServer(srv.Handler())
			defer ts.Close()
			srv.SetListenPort(testServerPort(ts))

			resp, body := doRawJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/ui-preference", map[string]any{"ui": "classic"}, map[string]string{auth.APITokenHeader: testDesktopToken})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("ui-preference save failed: %d %s", resp.StatusCode, string(body))
			}

			// Verify original content was preserved in settings.json.unreadable-*.
			matches, _ := filepath.Glob(filepath.Join(dir, "settings.json.unreadable-*"))
			if len(matches) != 1 {
				t.Fatalf("expected 1 preserved unreadable backup, got %v", matches)
			}
			kept, err := os.ReadFile(matches[0])
			if err != nil || string(kept) != tc.content {
				t.Fatalf("preserved content mismatch: got %q want %q", string(kept), tc.content)
			}

			// Verify new settings.json is valid JSON containing {"ui": "classic"}.
			updated, err := os.ReadFile(settingsPath)
			if err != nil {
				t.Fatal(err)
			}
			var parsed map[string]any
			if err := json.Unmarshal(updated, &parsed); err != nil || parsed["ui"] != "classic" {
				t.Fatalf("updated settings.json invalid: %s", string(updated))
			}
		})
	}

	// IO read failure (e.g., settings.json is a directory): refuse write with 500 and keep directory intact!
	dir := t.TempDir()
	settingsDir := filepath.Join(dir, "settings.json")
	if err := os.MkdirAll(settingsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		AppSettingsFilePath: settingsDir,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))

	resp, _ := doRawJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/ui-preference", map[string]any{"ui": "next"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusInternalServerError {
		t.Fatalf("expected 500 on IO-unreadable settings target, got %d", resp.StatusCode)
	}
}

// P2 #16: Multiple separate Range header fields must return 416 rather than selecting the first.
func TestMultipleRangeHeadersRejected(t *testing.T) {
	t.Parallel()
	root, _ := filepath.EvalSymlinks(t.TempDir())
	filePath := filepath.Join(root, "data.bin")
	if err := os.WriteFile(filePath, bytes.Repeat([]byte("X"), 1024), 0o600); err != nil {
		t.Fatal(err)
	}
	info, _ := os.Stat(filePath)
	mtimeStr := info.ModTime().UTC().Format(time.RFC3339Nano)
	fileSize := info.Size()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{root}})
		case "/v1/jobs/job-rng":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-rng",
				"op":     "report/make",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           filePath,
						"canonical_path": filePath,
						"exists":         true,
						"size_bytes":     fileSize,
						"mtime":          mtimeStr,
					}},
				},
			})
		case "/v1/library":
			_ = json.NewEncoder(w).Encode(map[string]any{"people": []any{}, "unassigned": []any{}})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      "up-token",
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{root},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()

	// 1. /v1/viewer-file with two separate Range headers -> 416.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(filePath), nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Add("Range", "bytes=0-10")
	req.Header.Add("Range", "bytes=20-30")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusRequestedRangeNotSatisfiable {
		t.Fatalf("viewer-file with multiple Range headers must return 416, got %d", resp.StatusCode)
	}

	// 2. /api/next/files/.../download with two separate Range headers -> 416.
	_, outBody := doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-rng/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
		} `json:"files"`
	}
	_ = json.Unmarshal(outBody, &outDoc)
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/next/files/jobs/job-rng/"+outDoc.Files[0].Receipt+"/download", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	req.Header.Add("Range", "bytes=0-10")
	req.Header.Add("Range", "bytes=20-30")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusRequestedRangeNotSatisfiable {
		t.Fatalf("next file download with multiple Range headers must return 416, got %d", resp.StatusCode)
	}
}

// P2 #18: Explicit "classic" UI preference must be honored even when Next UI is installed,
// and two settings pointing to the same external folder must not double-count totalBytes.
func TestExplicitClassicUIPreferenceAndExternalFolderDeduplication(t *testing.T) {
	t.Parallel()
	nextDir := t.TempDir()
	classicDir := t.TempDir()
	wsDir := t.TempDir()
	appSupportDir := t.TempDir()
	sharedExternal := t.TempDir()
	_ = os.WriteFile(filepath.Join(nextDir, "index.html"), []byte("<html>next</html>"), 0o600)
	_ = os.WriteFile(filepath.Join(classicDir, "index.html"), []byte("<html>classic</html>"), 0o600)
	_ = os.WriteFile(filepath.Join(sharedExternal, "big.bin"), make([]byte, 8192), 0o600)

	cfgPath := filepath.Join(wsDir, "config.toml")
	if err := writeConfigTOMLDocAtomically(cfgPath, map[string]any{
		"output_directory": sharedExternal,
		"log_dir":          sharedExternal, // second setting pointing to the exact same external folder
	}); err != nil {
		t.Fatal(err)
	}
	appSettings := filepath.Join(appSupportDir, "settings.json")

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		NextDistDir:         nextDir,
		ClassicWebDir:       classicDir,
		ConfigFilePath:      cfgPath,
		WorkspaceDir:        wsDir,
		AppSupportDir:       appSupportDir,
		AppSettingsFilePath: appSettings,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))

	// Don't follow redirects so we can inspect GET /.
	noRedirectClient := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}

	// Save explicit "classic" UI preference.
	resp, body := doRawJSON(t, noRedirectClient, http.MethodPost, ts.URL+"/api/ui-preference", map[string]any{"ui": "classic"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save classic UI pref failed: %d %s", resp.StatusCode, string(body))
	}

	// POST /api/next/settings MUST report ui: "classic" (not overridden by preferNextUI!).
	resp, body = doRawJSON(t, noRedirectClient, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("settings failed: %d %s", resp.StatusCode, string(body))
	}
	var settingsDoc map[string]any
	_ = json.Unmarshal(body, &settingsDoc)
	if settingsDoc["ui"] != "classic" {
		t.Fatalf("expected ui='classic' after saving classic preference, got %v", settingsDoc["ui"])
	}

	// GET / MUST serve Classic UI (200) instead of redirecting to /next/!
	resp, body = doRawJSON(t, noRedirectClient, http.MethodGet, ts.URL+"/", nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "classic") {
		t.Fatalf("expected GET / to serve Classic UI when saved ui='classic', got %d %q", resp.StatusCode, string(body))
	}

	// Storage summary must count sharedExternal (8192 bytes) ONCE in totalBytes, not twice (16384)!
	summary := srv.computeStorageSummary()
	if summary.Folders["output_directory"].Bytes != 8192 || summary.Folders["log_dir"].Bytes != 8192 {
		t.Fatalf("unexpected folder bytes: %+v", summary.Folders)
	}
	wantTotal := summary.AppData.Bytes + summary.Runtime.Bytes + summary.Workspace.Bytes + 8192
	if summary.Total != wantTotal {
		t.Fatalf("external folder double-counted: totalBytes=%d, want %d (app=%d rt=%d ws=%d)",
			summary.Total, wantTotal, summary.AppData.Bytes, summary.Runtime.Bytes, summary.Workspace.Bytes)
	}
}
