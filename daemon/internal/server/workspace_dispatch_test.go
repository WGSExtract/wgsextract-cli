package server

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/synctest"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestWorkspaceOwnershipActionFollow(t *testing.T) {
	for _, mode := range []string{"success", "status error", "abort"} {
		t.Run(mode, func(t *testing.T) {
			g := newWorkspaceGeneration(t.Context(), workspaceSnapshot{generation: 1, upstream: &url.URL{Scheme: "http", Host: "localhost"}, upstreamToken: "test"})
			var followed, logged bool
			client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				assertWorkspaceRefs(t, g, 1)
				var body string
				switch r.URL.Path {
				case "/v1/ops/inspect":
					body = `{"id":"job"}`
				case "/v1/jobs/job/events":
					followed = true
					body = "event: progress\ndata: {\"stage\":\"working\"}\n\n"
				case "/v1/jobs/job":
					if mode == "status error" {
						return nil, io.ErrUnexpectedEOF
					}
					body = `{"status":"succeeded"}`
				case "/v1/jobs/job/log":
					logged = true
					body = "finished\n"
				default:
					t.Fatalf("unexpected action request: %s", r.URL.Path)
				}
				return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body))}, nil
			})}
			s := &Server{workspace: g, upstreamClient: client}
			action := runner.ActionSpec{ServerOperation: map[string]any{"operation": "inspect"}}
			emit := func(ev map[string]any) {
				assertWorkspaceRefs(t, g, 1)
				if mode == "abort" && ev["type"] == "output" {
					panic(http.ErrAbortHandler)
				}
			}
			defer func() {
				p := recover()
				if mode == "abort" {
					if p != http.ErrAbortHandler {
						t.Errorf("panic = %v, want ErrAbortHandler", p)
					}
				} else if p != nil {
					panic(p)
				}
				if !followed || logged != (mode == "success") {
					t.Errorf("followed=%v logged=%v", followed, logged)
				}
				assertWorkspaceRefs(t, g, 0)
			}()
			_, err := s.runActionPreferringServer(t.Context(), action, runner.CommandContext{}, "", 0, nil, nil, false, "", nil, emit)
			if mode == "status error" {
				if !errors.Is(err, errJobStatusUnknown) {
					t.Errorf("status error: %v", err)
				}
			} else if err != nil {
				t.Error(err)
			}
		})
	}
}

type workspaceResponseRecorder struct {
	*httptest.ResponseRecorder
	onHeader func()
	onFlush  func()
}

func (w *workspaceResponseRecorder) WriteHeader(status int) {
	if w.onHeader != nil {
		w.onHeader()
	}
	w.ResponseRecorder.WriteHeader(status)
}

func (w *workspaceResponseRecorder) Flush() {
	w.ResponseRecorder.Flush()
	if w.onFlush != nil {
		w.onFlush()
	}
}

func TestWorkspaceOwnershipRerunFallthrough(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	s := &Server{workspace: g}
	// With no native backend, generic route validation must not hold the
	// lease from the earlier native rerun check.
	w := &workspaceResponseRecorder{ResponseRecorder: httptest.NewRecorder(), onHeader: func() { assertWorkspaceRefs(t, g, 0) }}
	r := desktopJSONRequest(t.Context(), http.MethodGet, "/v1/jobs/job/rerun", nil, nil)
	s.handleV1Proxy(w, r, requestAuthInfo{desktopAuthenticated: true, listenPort: 48201})
	if w.Code != http.StatusNotFound {
		t.Errorf("got %d: %s", w.Code, w.Body.String())
	}
	assertWorkspaceRefs(t, g, 0)
}

func TestWorkspaceOwnershipEventStream(t *testing.T) {
	for _, mode := range []string{"native", "proxy"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			data := workspaceSnapshot{generation: 1}
			if mode == "native" {
				data.nativeJobs, _ = ownershipManager(t, nil)
			} else {
				data.upstream = &url.URL{Scheme: "http", Host: "localhost"}
				data.upstreamToken = "test"
			}
			g := newWorkspaceGeneration(t.Context(), data)
			s := &Server{workspace: g}
			r := httptest.NewRequestWithContext(ctx, http.MethodGet, "/v1/jobs/events", nil)
			w := &workspaceResponseRecorder{ResponseRecorder: httptest.NewRecorder(), onFlush: func() {
				assertWorkspaceRefs(t, g, 1)
				if mode == "native" {
					cancel()
				}
			}}
			if mode == "native" {
				if !s.handleNativeV1Jobs(w, r, requestAuthInfo{}) {
					t.Fatal("native stream fell through")
				}
			} else {
				closed := false
				const event = "data: {}\n\n"
				s.upstreamClient = &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
					return &http.Response{
						StatusCode: http.StatusOK,
						Header:     http.Header{"Content-Type": {"text/event-stream"}},
						Body: leaseCheckedBody{strings.NewReader(event), func() {
							assertWorkspaceRefs(t, g, 1)
							closed = true
						}},
					}, nil
				})}
				s.forwardToUpstream(w, r, upstreamForwardSpec{method: r.Method, upstreamPath: r.URL.Path})
				if !closed || w.Body.String() != event {
					t.Errorf("closed=%v, body=%q", closed, w.Body.String())
				}
			}
			if !w.Flushed || w.Header().Get("Content-Type") != "text/event-stream" {
				t.Fatal("stream did not flush")
			}
			assertWorkspaceRefs(t, g, 0)
		})
	}
}

func TestWorkspaceOwnershipLibraryPublishedDuringShutdown(t *testing.T) {
	// Freeze the library's deferred disk flush. Only Close can write the
	// new snapshot before we check it.
	synctest.Test(t, func(t *testing.T) {
		s, err := New(Config{})
		if err != nil {
			t.Fatal(err)
		}
		dir := realServerTempDir(t)
		lib := library.NewService(library.Options{CacheDir: dir, AllowedRoots: []string{realServerTempDir(t)}})
		defer lib.Close()
		cachePath := filepath.Join(dir, library.DiskCacheFilename)
		cancel := s.serverCancel
		s.serverCancel = func() {
			cancel()
			s.UpdateNativeLibrary(lib)
			if _, err := lib.Snapshot(t.Context(), library.SnapshotOptions{}); err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(cachePath); !os.IsNotExist(err) {
				t.Fatalf("cache not pending: %v", err)
			}
		}
		if err := s.Close(); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(cachePath); err != nil {
			t.Errorf("shutdown did not flush the newly published library: %v", err)
		}
	})
}

func TestWorkspaceOwnershipRetainError(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		code   string
	}{
		{"forced swap", http.StatusConflict, "workspace_changed"},
		{"shutdown", http.StatusServiceUnavailable, "stopping"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, err := New(Config{})
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			owner, err := s.acquireWorkspace()
			if err != nil {
				t.Fatal(err)
			}
			defer owner.Release()
			if tc.name == "shutdown" {
				if err := s.Close(); err != nil {
					t.Fatal(err)
				}
			} else if _, err := s.UpdateWorkspace(nil, "", true); err != nil {
				t.Fatal(err)
			}
			check := func(site string, err error) {
				t.Helper()
				var herr *auth.HTTPError
				if !errors.As(err, &herr) || herr == nil || herr.Status != tc.status || herr.Code != tc.code {
					t.Errorf("%s: got %v, want %d %s", site, err, tc.status, tc.code)
				}
			}
			// Retain must fail before any of the producer callbacks can run.
			_, scanErr := s.libraryScans.StartDeep(owner, "version", nil)
			check("scan", scanErr)
			_, refErr := s.refProbeCache.getOrProbe(t.Context(), owner, "", false, nil)
			check("references", refErr)
			_, toolsErr := s.toolsProbeCache.getOrProbe(t.Context(), owner, false, false, nil, nil)
			check("tools", toolsErr)
			_, classicErr := s.classicToolsList.get(t.Context(), owner, nil, false, false, nil)
			check("classic", classicErr)
			assertWorkspaceRefs(t, owner.generation, 1)
		})
	}
}

func TestWorkspaceOwnershipShutdownAction(t *testing.T) {
	s, err := New(Config{})
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	action := runner.ActionSpec{ServerOperation: map[string]any{"operation": "inspect"}}
	_, err = s.runActionPreferringServer(t.Context(), action, runner.CommandContext{}, "", 0, nil, nil, false, "", nil, func(map[string]any) {})
	if !errors.Is(err, errJobCancelled) {
		t.Errorf("action during shutdown: got %v, want cancellation", err)
	}
}
