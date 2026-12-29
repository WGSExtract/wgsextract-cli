package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"testing/synctest"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestWorkspaceRetirementIdle(t *testing.T) {
	s, err := New(Config{})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	var live int
	for range 2000 {
		old := s.workspace
		if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
			t.Fatal(err)
		}
		if old.ctx.Err() != context.Canceled {
			live++
		}
	}
	if live != 0 || s.workspace.ctx.Err() != nil {
		t.Fatalf("%d idle predecessors still live; current context error = %v", live, s.workspace.ctx.Err())
	}
}

func TestWorkspaceRetirementStreamAndAction(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		addr := &url.URL{Scheme: "http", Host: "127.0.0.1:8888"}
		s, err := New(Config{UpstreamURL: addr, UpstreamToken: "old", APIToken: testDesktopToken})
		if err != nil {
			t.Fatal(err)
		}
		defer s.Close()
		old := s.workspace
		stream, writeStream := io.Pipe()
		events, writeEvents := io.Pipe()
		s.upstreamClient = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != addr.Host || r.Header.Get("Authorization") != "Bearer old" {
				t.Errorf("request changed upstream during follow: %s", r.URL)
			}
			resp := &http.Response{StatusCode: http.StatusOK, Header: make(http.Header)}
			switch r.URL.Path {
			case "/v1/jobs/stream/events":
				resp.Header.Set("Content-Type", "text/event-stream")
				resp.Body = stream
			case "/v1/ops/inspect":
				resp.Body = io.NopCloser(strings.NewReader(`{"id":"action"}`))
			case "/v1/jobs/action/events":
				resp.Body = events
			case "/v1/jobs/action":
				resp.Body = io.NopCloser(strings.NewReader(`{"status":"succeeded"}`))
			case "/v1/jobs/action/log":
				resp.Body = io.NopCloser(strings.NewReader("finished\n"))
			default:
				t.Errorf("unexpected request %s", r.URL)
				return nil, io.ErrUnexpectedEOF
			}
			return resp, nil
		})}
		w := httptest.NewRecorder()
		go s.Handler().ServeHTTP(w, desktopJSONRequest(t.Context(), http.MethodGet, "/v1/jobs/stream/events", nil, nil))
		action := runner.ActionSpec{ServerOperation: map[string]any{"operation": "inspect"}}
		var result runner.ActionRunResult
		var actionErr error
		go func() {
			result, actionErr = s.runActionPreferringServer(t.Context(), action, runner.CommandContext{}, "", 0, nil, nil, false, "", nil, func(map[string]any) {})
		}()
		synctest.Wait()
		assertWorkspaceRefs(t, old, 2)
		if !w.Flushed {
			writeStream.Close()
			writeEvents.Close()
			t.Fatalf("stream did not start: %d %s", w.Code, w.Body.String())
		}
		if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
			t.Error(err)
		}
		if old.ctx.Err() != nil {
			t.Error("replacement canceled active work")
		}
		const frame = "data: completed\n\n"
		if _, err := io.WriteString(writeStream, frame); err != nil {
			t.Error(err)
		}
		writeStream.Close()
		synctest.Wait()
		assertWorkspaceRefs(t, old, 1)
		if w.Body.String() != frame || old.ctx.Err() != nil {
			t.Errorf("stream output %q, old context error before action completed: %v", w.Body.String(), old.ctx.Err())
		}
		writeEvents.Close()
		synctest.Wait()
		if actionErr != nil || result.Stdout != "finished\n" {
			t.Errorf("action on retired workspace: %q, %v", result.Stdout, actionErr)
		}
		assertWorkspaceRefs(t, old, 0)
		if old.ctx.Err() != context.Canceled || s.workspace.ctx.Err() != nil {
			t.Error("finishing the last action did not cancel only the old generation")
		}
	})
}

func TestWorkspaceRetirementRace(t *testing.T) {
	s, err := New(Config{})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	for range 64 {
		owner, err := s.acquireWorkspace()
		if err != nil {
			t.Fatal(err)
		}
		old := owner.generation
		start := make(chan struct{})
		var wg sync.WaitGroup
		wg.Go(func() { <-start; owner.Release() })
		wg.Go(func() {
			<-start
			if child, err := owner.Retain(); err == nil {
				if child.generation != old || old.ctx.Err() != nil {
					t.Error("retained lease lost its generation")
				}
				child.Release()
			}
		})
		wg.Go(func() {
			<-start
			reader, err := s.acquireWorkspace()
			if err != nil {
				t.Error(err)
				return
			}
			defer reader.Release()
			if reader.mustSnapshot().ctx.Err() != nil {
				t.Error("new reader acquired a canceled generation")
			}
		})
		close(start)
		_, err = s.UpdateWorkspace(nil, "", false)
		wg.Wait()
		if err != nil {
			t.Fatal(err)
		}
		assertWorkspaceRefs(t, old, 0)
		if old.ctx.Err() != context.Canceled || s.workspace.ctx.Err() != nil {
			t.Fatalf("generation %d: old=%v current=%v", old.generation, old.ctx.Err(), s.workspace.ctx.Err())
		}
	}
}

func TestWorkspaceRetirementResultReaderAndManager(t *testing.T) {
	mgr, opts := ownershipManager(t, nil)
	s, err := New(Config{NativeJobManager: mgr})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	owner, err := s.acquireWorkspace()
	if err != nil {
		t.Fatal(err)
	}
	old := owner.generation
	releaseReader := s.acquireResultReader(old.generation)
	defer releaseReader()
	if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
		t.Fatal(err)
	}
	owner.Release()
	if old.ctx.Err() != context.Canceled {
		t.Error("retired workspace context still live with only a result reader")
	}
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	if s.waitForResultReaders(canceled, old.generation, 0) {
		t.Fatal("workspace retirement dropped an outstanding result reader")
	}
	releaseReader()
	if !s.waitForResultReaders(canceled, old.generation, 0) {
		t.Fatal("result reader did not drain independently")
	}
	if s.workspace.nativeJobs != mgr {
		t.Fatal("upstream replacement lost shared manager")
	}
	assertStoreHeld(t, opts)
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	assertStoreHeld(t, opts)
}

func TestWorkspaceRetirementSharedLibrary(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		// Only service shutdown should flush this snapshot before the debounce timer.
		dir := realServerTempDir(t)
		lib := library.NewService(library.Options{CacheDir: dir, AllowedRoots: []string{realServerTempDir(t)}})
		s, err := New(Config{NativeLibrary: lib})
		if err != nil {
			t.Fatal(err)
		}
		defer s.Close()
		if _, err := lib.Snapshot(t.Context(), library.SnapshotOptions{}); err != nil {
			t.Fatal(err)
		}
		path := filepath.Join(dir, library.DiskCacheFilename)
		old := s.workspace
		if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
			t.Fatal(err)
		}
		if old.ctx.Err() != context.Canceled {
			t.Error("retired context still live after replacement with a shared library")
		}
		if _, err := os.Stat(path); !os.IsNotExist(err) || s.currentNativeLibrary() != lib {
			t.Fatal("retirement closed or detached the shared library")
		}
		if err := s.Close(); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(path); err != nil {
			t.Errorf("server close did not flush library: %v", err)
		}
	})
}
