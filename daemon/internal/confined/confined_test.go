package confined

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestOpenRootConfinesReadsAndBlocksTraversalAndSymlinkEscape(t *testing.T) {
	outsideDir := t.TempDir()
	outsideFile := filepath.Join(outsideDir, "secret.txt")
	if err := os.WriteFile(outsideFile, []byte("top-secret"), 0o600); err != nil {
		t.Fatalf("write outside file: %v", err)
	}

	rootDir := t.TempDir()
	subDir := filepath.Join(rootDir, "assets")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatalf("mkdir assets: %v", err)
	}
	insideFile := filepath.Join(subDir, "app.js")
	if err := os.WriteFile(insideFile, []byte("console.log('ok');"), 0o644); err != nil {
		t.Fatalf("write inside file: %v", err)
	}
	rootIndex := filepath.Join(rootDir, "index.html")
	if err := os.WriteFile(rootIndex, []byte("<html>ok</html>"), 0o644); err != nil {
		t.Fatalf("write index.html: %v", err)
	}

	// Create a symlink inside rootDir pointing to outsideFile.
	escapeLink := filepath.Join(rootDir, "escape.txt")
	if err := os.Symlink(outsideFile, escapeLink); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlink creation unavailable on Windows without privileges: %v", err)
		}
		t.Fatalf("symlink: %v", err)
	}

	// Create an internal symlink pointing inside rootDir.
	internalLink := filepath.Join(rootDir, "ok-link.js")
	if err := os.Symlink(filepath.Join("assets", "app.js"), internalLink); err != nil {
		t.Fatalf("internal symlink: %v", err)
	}

	r, err := OpenRoot(rootDir)
	if err != nil {
		t.Fatalf("OpenRoot: %v", err)
	}
	defer r.Close()

	// 1. Valid file inside root succeeds.
	got, err := r.ReadFile("assets/app.js", 1024)
	if err != nil {
		t.Fatalf("ReadFile valid: %v", err)
	}
	if string(got) != "console.log('ok');" {
		t.Fatalf("unexpected content: %q", got)
	}

	// 2. Relative traversal is rejected EVEN when the normalized filename exists inside root.
	for _, bad := range []string{
		"../secret.txt",
		"../index.html",
		"assets/../../index.html",
		"assets/../index.html",
		`assets\app.js`,
		"/index.html",
		"index.html\x00.js",
		"C:index.html",
		".",
		"",
	} {
		if _, err := r.ReadFile(bad, 1024); !errors.Is(err, ErrOutsideRoot) {
			t.Fatalf("expected ErrOutsideRoot for %q, got %v", bad, err)
		}
	}

	// 3. Absolute path is rejected.
	if _, err := r.ReadFile(outsideFile, 1024); !errors.Is(err, ErrOutsideRoot) {
		t.Fatalf("expected ErrOutsideRoot for absolute path, got %v", err)
	}

	// 4. Symlink escaping outside root is rejected by os.Root.
	if _, err := r.ReadFile("escape.txt", 1024); err == nil {
		t.Fatal("expected symlink escape outside root to fail")
	}

	// 5. Internal relative symlink inside root succeeds.
	gotLink, err := r.ReadFile("ok-link.js", 1024)
	if err != nil {
		t.Fatalf("expected in-root symlink to succeed: %v", err)
	}
	if string(gotLink) != "console.log('ok');" {
		t.Fatalf("unexpected in-root symlink content: %q", gotLink)
	}

	// 6. maxBytes limit is enforced.
	if _, err := r.ReadFile("assets/app.js", 5); err == nil {
		t.Fatal("expected ReadFile to fail when file exceeds maxBytes")
	}

	// 7. Directory open returns error / os.ErrNotExist for ServeFile.
	if _, err := r.ReadFile("assets", 1024); err == nil {
		t.Fatal("expected ReadFile on directory to fail")
	}

	// 8. ServeFileWithHeaders supports HTTP Range requests and custom headers cleanly.
	req := httptest.NewRequest(http.MethodGet, "/next/assets/app.js", nil)
	req.Header.Set("Range", "bytes=0-6")
	rec := httptest.NewRecorder()
	if err := r.ServeFileWithHeaders(rec, req, "assets/app.js", "text/javascript; charset=utf-8", "no-cache"); err != nil {
		t.Fatalf("ServeFileWithHeaders: %v", err)
	}
	if rec.Code != http.StatusPartialContent || rec.Body.String() != "console" {
		t.Fatalf("unexpected range response: code=%d body=%q", rec.Code, rec.Body.String())
	}
	if got := rec.Header().Get("Cache-Control"); got != "no-cache" {
		t.Fatalf("unexpected Cache-Control: %q", got)
	}
}
