//go:build !windows

package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// P1 #6: A named pipe (POSIX FIFO) with no writer must never hang HEAD/GET viewer-file,
// job outputs listing, or artifact file validation.
func TestFIFONamedPipeDoesNotHangValidation(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	fifoPath := filepath.Join(root, "hang.fifo")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1":
			_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{root}})
		case "/v1/jobs/job-fifo":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-fifo",
				"op":     "report/make",
				"status": "succeeded",
				"result": map[string]any{
					"outputs": []map[string]any{{
						"path":           fifoPath,
						"canonical_path": fifoPath,
						"exists":         true,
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
		ViewerAllowedRoots: []string{root},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := &http.Client{Timeout: 2 * time.Second}

	// 1. HEAD /v1/viewer-file on FIFO -> 403 not_regular without hanging!
	resp, _ := doRawJSON(t, client, http.MethodHead, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(fifoPath), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("HEAD viewer-file on FIFO must return 403, got %d", resp.StatusCode)
	}

	// 2. GET /v1/viewer-file on FIFO -> 403 not_regular without hanging!
	resp, body := doRawJSON(t, client, http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(fifoPath), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("GET viewer-file on FIFO must return 403, got %d %s", resp.StatusCode, string(body))
	}

	// 3. GET /api/next/jobs/job-fifo/outputs -> state:"denied" without hanging!
	resp, body = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/jobs/job-fifo/outputs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("outputs on FIFO failed: %d %s", resp.StatusCode, string(body))
	}
	var outDoc struct {
		Files []struct {
			Receipt string `json:"receipt"`
			State   string `json:"state"`
		} `json:"files"`
	}
	_ = json.Unmarshal(body, &outDoc)
	if len(outDoc.Files) != 1 || outDoc.Files[0].State != "denied" {
		t.Fatalf("expected denied state for FIFO output, got %s", string(body))
	}

	// 4. GET /api/next/files/jobs/job-fifo/{receipt}/download -> 403 without hanging!
	resp, _ = doRawJSON(t, client, http.MethodGet, ts.URL+"/api/next/files/jobs/job-fifo/"+outDoc.Files[0].Receipt+"/download", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("file download on FIFO must return 403, got %d", resp.StatusCode)
	}
}
