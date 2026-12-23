package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/viewer"
)

// The viewer reads a job's track in many requests after the one that opened it (#2995).
func TestFingerprintedViewerTracksStayReadableAfterOpening(t *testing.T) {
	t.Parallel()
	for name, index := range map[string]string{"made.bam": ".bai", "made.vcf.gz": ".tbi"} {
		t.Run(name, func(t *testing.T) {
			content := strings.Repeat("0123456789abcdef", 256)
			var track string
			f := newViewerTestFixture(t, func(cfg *Config, fx *viewerTestFixture) {
				track = filepath.Join(fx.libraryDir, name)
				for path, data := range map[string]string{track: content, track + index: "index"} {
					if err := os.WriteFile(path, []byte(data), 0o644); err != nil {
						t.Fatal(err)
					}
				}
				size, exists := int64(len(content)), true
				job := jobSnapshot{ID: "job-made", Status: "succeeded", Result: &jobResultSnapshot{Outputs: []jobFileRecord{{
					Path: track, Exists: &exists, SizeBytes: &size, Fingerprint: testWGSEFP1(t, []byte(content)),
				}}}}
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					switch r.URL.Path {
					case "/v1":
						_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{fx.libraryDir}})
					case "/v1/jobs/job-made":
						_ = json.NewEncoder(w).Encode(job)
					case "/v1/library":
						_ = json.NewEncoder(w).Encode(librarySnapshot{})
					default:
						w.WriteHeader(http.StatusNotFound)
					}
				}))
				t.Cleanup(upstream.Close)
				cfg.UpstreamURL, _ = url.Parse(upstream.URL)
				cfg.UpstreamToken = "upstream-token-0123456789abcdef0123456789"
			})

			opened := f.postJSON(t, "/api/viewer/open-context", map[string]any{"source": "result", "jobId": "job-made", "outputIndex": 0}, f.apiToken)
			body, _ := io.ReadAll(opened.Body)
			_ = opened.Body.Close()
			var session viewer.Session
			if err := json.Unmarshal(body, &session); err != nil || len(session.Files.Tracks) == 0 {
				t.Fatalf("open = %d %s", opened.StatusCode, body)
			}
			made := session.Files.Tracks[0]
			read := func(byteRange string) (int, string) {
				t.Helper()
				req, err := http.NewRequest(http.MethodGet, f.baseURL+made.URL, nil)
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(viewer.TokenHeader, made.Headers[strings.ToLower(viewer.TokenHeader)])
				req.Header.Set("Range", byteRange)
				resp, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				got, _ := io.ReadAll(resp.Body)
				return resp.StatusCode, string(got)
			}
			for byteRange, want := range map[string]string{
				"bytes=0-15": content[:16], "bytes=1003-1010": content[1003:1011], "bytes=4080-4095": content[4080:],
			} {
				if status, got := read(byteRange); status != http.StatusPartialContent || got != want {
					t.Errorf("%s = %d %q, want 206 %q", byteRange, status, got, want)
				}
			}

			swapContent(t, track, "0123", "3210", rewriteInPlace)
			if status, got := read("bytes=0-15"); status != http.StatusConflict {
				t.Errorf("a track edited after opening = %d %q, want 409", status, got)
			}
		})
	}
}
