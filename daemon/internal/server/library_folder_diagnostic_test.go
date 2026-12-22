package server

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestFolderScanDiagnostic(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX link fixture")
	}
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(base, "real")
	link := filepath.Join(base, "link")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	if !writeFolderScanDiagnostic(rec, link, &jobs.RequestError{Status: 403, Code: "path_not_allowed"}) {
		t.Fatal("refusal was not explained")
	}
	var got struct {
		Error struct{ Code, Message, Path string }
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if rec.Code != 403 || got.Error.Code != "folder_link" || got.Error.Path != target || !strings.Contains(got.Error.Message, "Choose the real folder") {
		t.Fatalf("unexpected response %s", rec.Body.String())
	}
	untouched := httptest.NewRecorder()
	if writeFolderScanDiagnostic(untouched, link, &jobs.RequestError{Status: 409, Code: "library_changed"}) {
		t.Fatal("unrelated error replaced")
	}
}
