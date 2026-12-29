package server

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"testing/synctest"
)

func assertWorkspaceRefs(t *testing.T, g *workspaceGeneration, want int) {
	t.Helper()
	g.mu.Lock()
	got := g.refs
	g.mu.Unlock()
	if got != want {
		t.Errorf("generation %d: got %d leases, want %d", g.generation, got, want)
	}
}

// Register before the fixture's drain callbacks so both the original and
// any replacement generation are checked after the handlers have returned.
func checkWorkspaceDrainedAtCleanup(t *testing.T, s *Server) {
	t.Helper()
	s.workspaceMu.RLock()
	initial := s.workspace
	s.workspaceMu.RUnlock()
	t.Cleanup(func() {
		s.workspaceMu.RLock()
		current := s.workspace
		s.workspaceMu.RUnlock()
		assertWorkspaceRefs(t, initial, 0)
		if current != initial {
			assertWorkspaceRefs(t, current, 0)
		}
	})
}

type leaseCheckedBody struct {
	io.Reader
	onClose func()
}

func (b leaseCheckedBody) Close() error { b.onClose(); return nil }

func TestWorkspaceOwnershipProxy(t *testing.T) {
	for _, mode := range []string{"success", "redirect", "cancel"} {
		t.Run(mode, func(t *testing.T) {
			g := newWorkspaceGeneration(t.Context(), workspaceSnapshot{generation: 1, upstream: &url.URL{Scheme: "http", Host: "localhost"}, upstreamToken: "test"})
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			closed := false
			client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				assertWorkspaceRefs(t, g, 1)
				if mode == "cancel" {
					cancel()
					<-r.Context().Done()
					return nil, r.Context().Err()
				}
				status := http.StatusOK
				if mode == "redirect" {
					status = http.StatusFound
				}
				return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: leaseCheckedBody{strings.NewReader(`{}`), func() { assertWorkspaceRefs(t, g, 1); closed = true }}}, nil
			})}
			s := &Server{workspace: g, upstreamClient: client}
			w := httptest.NewRecorder()
			s.forwardToUpstream(w, httptest.NewRequestWithContext(ctx, http.MethodGet, "/", nil), upstreamForwardSpec{method: http.MethodGet, upstreamPath: "/"})
			if closed != (mode != "cancel") {
				t.Errorf("body closed: %v", closed)
			}
			if mode == "redirect" && w.Code != http.StatusBadGateway {
				t.Errorf("redirect status %d", w.Code)
			}
			assertWorkspaceRefs(t, g, 0)
		})
	}
}

func TestWorkspaceOwnershipShutdownStopsDispatch(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	g.cancel()
	s := &Server{workspace: g}
	w := httptest.NewRecorder()
	if !s.handleNativeV1Jobs(w, httptest.NewRequest(http.MethodGet, "/v1/jobs", nil), requestAuthInfo{}) || w.Code != http.StatusServiceUnavailable {
		t.Errorf("shutdown fell through to proxy or returned %d", w.Code)
	}
	assertWorkspaceRefs(t, g, 0)
}

func TestWorkspaceOwnershipToolsWaiters(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		s, err := New(Config{WorkspaceDir: t.TempDir(), ToolsInventoryProvider: func(context.Context, bool) (map[string]any, error) {
			<-release
			return nil, errors.New("probe failed")
		}})
		if err != nil {
			t.Fatal(err)
		}
		defer s.Close()
		g := s.workspace
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		for _, waitCtx := range []context.Context{ctx, t.Context()} {
			go func() {
				if _, err := s.cachedNextTools(waitCtx, false, false); err == nil {
					t.Error("expected probe failure or cancellation")
				}
			}()
			synctest.Wait()
		}
		assertWorkspaceRefs(t, g, 3)
		cancel()
		synctest.Wait()
		assertWorkspaceRefs(t, g, 2)
		if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
			t.Error(err)
		}
		assertWorkspaceRefs(t, g, 2)
		if g.ctx.Err() != nil {
			t.Error("graceful swap canceled an active probe")
		}
		close(release)
		synctest.Wait()
		assertWorkspaceRefs(t, g, 0)
		if g.ctx.Err() != context.Canceled {
			t.Error("probe completion left its generation live")
		}
	})
}
