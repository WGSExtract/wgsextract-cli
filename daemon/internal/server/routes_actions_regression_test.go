package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

type generationChangingReader struct {
	io.Reader
	change func()
}

func (r *generationChangingReader) Read(p []byte) (int, error) {
	if r.change != nil {
		r.change()
		r.change = nil
	}
	return r.Reader.Read(p)
}

func TestFileStateRejectsGenerationChangeDuringDecode(t *testing.T) {
	s, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	s.manifest = &runner.BundleManifest{}
	s.bundleGeneration = 1
	body := &generationChangingReader{Reader: strings.NewReader(`{}`), change: func() { s.bundleMu.Lock(); s.bundleGeneration = 2; s.bundleMu.Unlock() }}
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:1234/api/file-state", body)
	req.RemoteAddr = "127.0.0.1:1235"
	req.Header.Set("X-WGSE-Bundle-Generation", "1")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	s.handleFileState(rec, auth.WithLocalPort(req, 1234), requestAuthInfo{listenPort: 1234, desktopAuthenticated: true})
	if rec.Code != http.StatusPreconditionFailed {
		t.Fatalf("file state returned %d: %s", rec.Code, rec.Body.String())
	}
}

func TestActiveActionRunEarlyCancellation(t *testing.T) {
	var run activeActionRun
	run.cancel()
	called := false
	run.setStop(func() { called = true })
	if !called {
		t.Fatal("early cancellation was lost")
	}
}
