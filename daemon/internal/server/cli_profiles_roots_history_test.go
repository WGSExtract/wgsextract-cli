package server_test

import (
	"bytes"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func TestCLIOnlyProfileEnforcesBearerAuthAndBlocksDesktopAdminRoutes(t *testing.T) {
	t.Parallel()
	tmp := realExternalServerTempDir(t)
	allowed := filepath.Join(tmp, "allowed")
	opOnly := filepath.Join(tmp, "op-only")
	if err := os.MkdirAll(allowed, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(opOnly, 0o755); err != nil {
		t.Fatal(err)
	}
	sample := filepath.Join(allowed, "sample.txt")
	if err := os.WriteFile(sample, []byte("0123456789abcdef"), 0o600); err != nil {
		t.Fatal(err)
	}
	denied := filepath.Join(tmp, "sibling.txt")
	if err := os.WriteFile(denied, []byte("secret-sibling"), 0o600); err != nil {
		t.Fatal(err)
	}

	jobsDir := filepath.Join(tmp, "jobs")
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowed, opOnly},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = mgr.Close(t.Context()) }()

	lib := library.NewService(library.Options{
		AllowedRoots: []string{allowed, opOnly},
		BrowseRoots:  []string{allowed},
		RegistryPath: filepath.Join(tmp, "library.json"),
	})

	token, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatal(err)
	}
	srv, err := server.New(server.Config{
		APIToken:           token,
		CLIOnly:            true,
		CLIVersion:         "0.16.1-test",
		NativeJobManager:   mgr,
		NativeLibrary:      lib,
		PreflightAllowed:   []string{allowed, opOnly},
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{allowed, opOnly},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = srv.Close() }()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)

	// SyncRemoteListenerFromConfig must be a no-op in CLIOnly mode.
	status, err := srv.SyncRemoteListenerFromConfig()
	if err != nil || status.Listening {
		t.Fatalf("expected SyncRemoteListenerFromConfig to stay disabled in CLIOnly mode, got status=%+v err=%v", status, err)
	}

	// Unauthenticated /v1/health succeeds on loopback.
	resp, err := http.Get(ts.URL + "/v1/health")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/health status = %d, want 200", resp.StatusCode)
	}

	// X-GFC-Token alone must NOT authorize /v1 in CLI-only mode.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, token)
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("X-GFC-Token on CLI-only /v1/jobs = %d, want 401", resp.StatusCode)
	}
	if got := resp.Header.Get("WWW-Authenticate"); got != "Bearer" {
		t.Fatalf("WWW-Authenticate = %q, want Bearer", got)
	}

	// Authorization: Bearer authorizes /v1, /v1/jobs, /v1/browse, /v1/viewer-file.
	bearerGet := func(path string, extraHeaders map[string]string) *http.Response {
		t.Helper()
		r, err := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		r.Header.Set("Authorization", "Bearer "+token)
		for k, v := range extraHeaders {
			r.Header.Set(k, v)
		}
		res, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}

	resp = bearerGet("/v1", nil)
	var indexDoc map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&indexDoc); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || indexDoc["name"] != "wgsextract" {
		t.Fatalf("GET /v1 = (%d, %+v), want 200 wgsextract", resp.StatusCode, indexDoc)
	}

	// /v1/browse must expose ONLY explicit BrowseRoots (allowed), NOT operation-only opOnly.
	resp = bearerGet("/v1/browse", nil)
	var browseDoc struct {
		Entries []struct {
			Name string `json:"name"`
		} `json:"entries"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&browseDoc); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || len(browseDoc.Entries) != 1 || browseDoc.Entries[0].Name != "allowed" {
		t.Fatalf("GET /v1/browse = (%d, %+v), want only 'allowed'", resp.StatusCode, browseDoc.Entries)
	}

	// /v1/browse?picker=1 is desktop-only and must not expose raw absolute paths in CLI-only mode.
	resp = bearerGet("/v1/browse?picker=1", nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest && resp.StatusCode != http.StatusNotFound {
		t.Fatalf("GET /v1/browse?picker=1 = %d, want 400 or 404", resp.StatusCode)
	}

	// /v1/viewer-file serves an allowed byte range and refuses a denied sibling.
	resp = bearerGet("/v1/viewer-file?path="+sample, map[string]string{"Range": "bytes=2-5"})
	var rangeBuf bytes.Buffer
	_, _ = rangeBuf.ReadFrom(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusPartialContent || rangeBuf.String() != "2345" {
		t.Fatalf("GET /v1/viewer-file allowed range = (%d, %q), want (206, %q)", resp.StatusCode, rangeBuf.String(), "2345")
	}

	resp = bearerGet("/v1/viewer-file?path="+denied, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("GET /v1/viewer-file denied sibling = %d, want 403", resp.StatusCode)
	}

	// Desktop settings, remote-access, config, shutdown, and UI routes MUST return 404
	// even when presenting the CLI token in Authorization: Bearer or X-GFC-Token.
	desktopRoutes := []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodPost, "/api/next/settings/allowed-roots", `{"add":["/tmp"]}`},
		{http.MethodPost, "/api/remote-access/config", `{"enabled":true}`},
		{http.MethodGet, "/api/remote-access/status", ""},
		{http.MethodPost, "/api/config/save", `{}`},
		{http.MethodPost, "/api/shutdown", `{}`},
		{http.MethodPost, "/api/next/settings/save", `{}`},
		{http.MethodGet, "/", ""},
		{http.MethodGet, "/next/", ""},
	}
	for _, tc := range desktopRoutes {
		for _, hdr := range []string{"Authorization", auth.APITokenHeader} {
			var bodyReader *strings.Reader
			if tc.body != "" {
				bodyReader = strings.NewReader(tc.body)
			} else {
				bodyReader = strings.NewReader("")
			}
			r, _ := http.NewRequest(tc.method, ts.URL+tc.path, bodyReader)
			if tc.method == http.MethodPost {
				r.Header.Set("Content-Type", "application/json")
			}
			if hdr == "Authorization" {
				r.Header.Set("Authorization", "Bearer "+token)
			} else {
				r.Header.Set(auth.APITokenHeader, token)
			}
			res, err := http.DefaultClient.Do(r)
			if err != nil {
				t.Fatal(err)
			}
			res.Body.Close()
			if res.StatusCode != http.StatusNotFound {
				t.Fatalf("%s %s with %s = %d, want 404", tc.method, tc.path, hdr, res.StatusCode)
			}
		}
	}
}

func TestCLIOnlyMCPModeBlocksV1AndDesktopRoutes(t *testing.T) {
	t.Parallel()
	token, _ := auth.GenerateAPIToken()
	mcpToken, _ := auth.GenerateAPIToken()
	srv, err := server.New(server.Config{
		MCPJobManager:    newTestMCPManager(t, false),
		APIToken:         token,
		CLIOnly:          true,
		MCPEnabled:       true,
		MCPToken:         mcpToken,
		PreflightAllowed: []string{},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = srv.Close() }()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)

	for _, path := range []string{"/v1", "/v1/health", "/v1/jobs", "/api/remote-access/status"} {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		req.Header.Set("Authorization", "Bearer "+mcpToken)
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != http.StatusNotFound {
			t.Fatalf("MCP-only CLI mode GET %s = %d, want 404", path, res.StatusCode)
		}
	}
}

func TestTrailingSpaceBrowseRootDoesNotAuthorizeTrimmedSibling(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("trailing spaces in directory names are not distinct on Windows")
	}
	tmp := realExternalServerTempDir(t)
	spaced := filepath.Join(tmp, "data ")
	trimmed := filepath.Join(tmp, "data")
	if err := os.MkdirAll(spaced, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(trimmed, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(spaced, "inside-spaced.txt"), []byte("spaced"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(trimmed, "inside-trimmed.txt"), []byte("trimmed"), 0o600); err != nil {
		t.Fatal(err)
	}

	lib := library.NewService(library.Options{
		AllowedRoots: []string{spaced},
		BrowseRoots:  []string{spaced},
		RegistryPath: filepath.Join(tmp, "library.json"),
	})

	rootsListing, err := lib.Browse(t.Context(), "", "", true)
	if err != nil {
		t.Fatal(err)
	}
	if len(rootsListing.Entries) != 1 || rootsListing.Entries[0].Name != "data " {
		t.Fatalf("root listing = %+v, want single 'data ' entry", rootsListing.Entries)
	}
	childListing, err := lib.Browse(t.Context(), rootsListing.Entries[0].Root, "", true)
	if err != nil {
		t.Fatal(err)
	}
	if len(childListing.Entries) != 1 || childListing.Entries[0].Name != "inside-spaced.txt" {
		t.Fatalf("child listing = %+v, want only inside-spaced.txt", childListing.Entries)
	}
}

func TestExplicitZeroHistoryPolicyPrunesPrunableRecords(t *testing.T) {
	t.Parallel()
	jobsDir := filepath.Join(t.TempDir(), "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	rec := map[string]any{
		"schema":   "wgsextract.job/1",
		"id":       "job-old-001",
		"op":       "inspect",
		"kind":     "job",
		"status":   "succeeded",
		"created":  "2025-01-01T00:00:00Z",
		"finished": "2025-01-01T00:01:00Z",
		"params":   map[string]any{},
	}
	raw, _ := json.Marshal(rec)
	if err := os.WriteFile(filepath.Join(jobsDir, "job-old-001.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}

	// High MinJobs protects the record even with tiny MaxBytes.
	mgrKeep, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		HistoryPolicy: jobs.HistoryPolicy{
			MinJobs:  5,
			MaxBytes: 1,
			Explicit: true,
		},
	}))
	if err != nil {
		t.Fatal(err)
	}
	if got := mgrKeep.HistoryUsage().Jobs; got != 1 {
		_ = mgrKeep.Close(t.Context())
		t.Fatalf("with MinJobs=5 expected 1 preserved job, got %d", got)
	}
	_ = mgrKeep.Close(t.Context())

	// Explicit MinJobs=0, MaxBytes=0 prunes the prunable record on startup.
	mgrPrune, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		HistoryPolicy: jobs.HistoryPolicy{
			MinJobs:  0,
			MaxBytes: 0,
			Explicit: true,
		},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = mgrPrune.Close(t.Context()) }()
	if got := mgrPrune.HistoryUsage().Jobs; got != 0 {
		t.Fatalf("with Explicit MinJobs=0 MaxBytes=0 expected 0 jobs after pruning, got %d", got)
	}
}

func realExternalServerTempDir(t *testing.T) string {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return root
}
