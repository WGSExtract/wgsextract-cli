package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestParseToolProbeProgress(t *testing.T) {
	raw := []byte(`{"type":"progress","stage":"probe","step":"optional","message":"Checking optional tools (14/55)","fraction":0.2545}`)
	progress, ok := parseToolProbeProgress(raw)
	if !ok {
		t.Fatal("expected probe progress to parse")
	}
	if progress.Checked != 14 || progress.Total != 55 || progress.Group != "optional" {
		t.Fatalf("unexpected progress: %+v", progress)
	}
	if progress.Fraction < 0.25 || progress.Fraction > 0.26 {
		t.Fatalf("unexpected fraction: %v", progress.Fraction)
	}

	if _, ok := parseToolProbeProgress([]byte(`{"type":"progress","stage":"start","message":"tools list"}`)); ok {
		t.Fatal("non-probe progress stage should be ignored")
	}
	if _, ok := parseToolProbeProgress([]byte(`{"type":"progress","stage":"probe","message":"Checking optional tools (60/55)"}`)); ok {
		t.Fatal("out-of-range progress count should be rejected")
	}
}

func TestHandleNextToolsStreamsNDJSONProgress(t *testing.T) {
	readingResult := make(chan struct{})
	releaseResult := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseResult) }) }
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/ops/tools/list":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"id":"deps-job-1"}`))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/deps-job-1/events":
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("event: progress\ndata: {\"type\":\"progress\",\"stage\":\"probe\",\ndata: \"step\":\"mandatory\",\"message\":\"Checking mandatory tools (3/6)\",\"fraction\":0.5}\n\n"))
			_, _ = w.Write([]byte("event: progress\ndata: {\"type\":\"progress\",\"stage\":\"probe\",\"step\":\"optional\",\"message\":\"Checking optional tools (6/6)\",\"fraction\":1.0}\n\n"))
			_, _ = w.Write([]byte("event: status\ndata: {\"type\":\"status\",\"status\":\"succeeded\"}\n\n"))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"jobs":[]}`))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/deps-job-1":
			close(readingResult)
			<-releaseResult
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"deps-job-1","status":"succeeded","result":{"details":{"tools":[{"name":"samtools","group":"mandatory","path":"/usr/bin/samtools","version":"samtools 1.24"}]}}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer upstream.Close()
	defer release()

	upURL, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatalf("parse upstream url: %v", err)
	}
	cfgPath := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(cfgPath, []byte("[server]\nallowed_paths = []\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var stopCalled atomic.Bool
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "upstream-secret",
		JobServerLifecycle: &JobServerLifecycle{
			Stop: func(context.Context) error {
				stopCalled.Store(true)
				return nil
			},
			Start: func(context.Context) (*url.URL, string, bool, error) {
				return upURL, "replacement-secret", false, nil
			},
		},
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	req, err := http.NewRequest(http.MethodPost, ts.URL+"/api/next/tools", bytes.NewReader([]byte(`{"diagnostics":true}`)))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/x-ndjson, application/json")
	req.Header.Set(auth.APITokenHeader, testDesktopToken)

	resp, err := ts.Client().Do(req)
	if err != nil {
		t.Fatalf("do request: %v", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", resp.StatusCode)
	}
	if ct := resp.Header.Get("Content-Type"); !strings.Contains(ct, "application/x-ndjson") {
		t.Fatalf("expected application/x-ndjson content-type, got %q", ct)
	}

	// Events have completed and the idle listing is empty, but the terminal
	// tools result is still being read. Restart must retain that old listener.
	<-readingResult
	ws := srv.snapshotWorkspace()
	waitingOnReader := make(chan uint64, 1)
	srv.onResultReaderWait = func(gen uint64) { waitingOnReader <- gen }
	restartDone := make(chan string, 1)
	restartJoined := make(chan struct{})
	go func() {
		defer close(restartJoined)
		restartDone <- srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath)
	}()
	defer func() {
		release()
		<-restartJoined
	}()
	select {
	case gen := <-waitingOnReader:
		if gen != ws.generation || stopCalled.Load() {
			t.Fatalf("restart did not retain tools reader generation %d (wait=%d stop=%v)", ws.generation, gen, stopCalled.Load())
		}
	case outcome := <-restartDone:
		t.Fatalf("restart returned %q before the pending tools result read completed", outcome)
	}
	release()
	var buf bytes.Buffer
	_, _ = buf.ReadFrom(resp.Body)
	outcome := <-restartDone
	if outcome != "applied" || !stopCalled.Load() || srv.snapshotWorkspace().generation <= ws.generation {
		t.Fatalf("restart after tools read = %q, stop=%v", outcome, stopCalled.Load())
	}
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != 3 {
		t.Fatalf("expected 3 NDJSON events (2 progress + 1 complete), got %d:\n%s", len(lines), buf.String())
	}
	var first, last map[string]any
	if err := json.Unmarshal([]byte(lines[0]), &first); err != nil {
		t.Fatalf("unmarshal progress: %v", err)
	}
	if first["type"] != "progress" || first["checked"] != float64(3) || first["total"] != float64(6) {
		t.Fatalf("unexpected first event: %+v", first)
	}
	if err := json.Unmarshal([]byte(lines[2]), &last); err != nil {
		t.Fatalf("unmarshal complete: %v", err)
	}
	if last["type"] != "complete" {
		t.Fatalf("expected complete event, got %+v", last)
	}
	inv, ok := last["inventory"].(map[string]any)
	if !ok || inv["status"] != "ok" {
		t.Fatalf("unexpected inventory in complete event: %+v", last["inventory"])
	}
}

func Test2969ExtractToolVersion(t *testing.T) {
	for _, tc := range []struct{ raw, want string }{
		{"Unknown", ""},
		{"Python 3.12.16", "3.12.16"},
		{"bsdtar 3.7.4 - libarchive 3.7.4", "3.7.4"},
		{"ExpansionHunter v5.0.0", "5.0.0"},
	} {
		t.Run(tc.raw, func(t *testing.T) {
			if got := extractToolVersion(tc.raw); got != tc.want {
				t.Fatalf("extractToolVersion(%q) = %q, want %q", tc.raw, got, tc.want)
			}
		})
	}
}

func Test2969UnknownToolVersionRemainsInstalled(t *testing.T) {
	entry, ok := normalizeToolEntry(map[string]any{
		"name": "samtools", "path": "/tools/samtools", "version": "Unknown",
	}, false, "mandatory")
	if !ok || entry["status"] != "installed" {
		t.Fatalf("unknown version must not change availability: %#v", entry)
	}
	if _, exists := entry["version"]; exists {
		t.Fatalf("desktop must receive no version field: %#v", entry)
	}
}
