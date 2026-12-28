package server

import (
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestViewerSettingsClosesDirectoryAfterPolicyRestoreFailure(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("fd inspection uses procfs")
	}
	dir := t.TempDir()
	config := filepath.Join(dir, "config.toml")
	if err := os.WriteFile(config, []byte("x=1\n"), 0600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	restoreErr := errors.New("thread policy restore failed")
	calls := 0
	restore := dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
		calls++
		if err := fn(); err != nil {
			return err
		}
		if calls == 2 {
			return restoreErr
		}
		return nil
	})
	defer restore()
	_, _, err = srv.readViewerSettingsTOMLCached(t.Context(), config)
	if !errors.Is(err, restoreErr) {
		t.Fatalf("restore error=%v", err)
	}
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		target, _ := os.Readlink(filepath.Join("/proc/self/fd", entry.Name()))
		if target == dir {
			t.Errorf("leaked settings directory fd %s", entry.Name())
		}
	}
}

func TestViewerLibraryTracksPreserveCaseAtRootAndInPersonFolder(t *testing.T) {
	fx := newViewerTestFixture(t, nil)
	for _, dir := range []string{fx.libraryDir, filepath.Join(fx.libraryDir, "person")} {
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
		for _, name := range []string{"Sample.bam", "sample.bam"} {
			if err := os.WriteFile(filepath.Join(dir, name), []byte(name), 0600); err != nil {
				t.Fatal(err)
			}
		}
		upper, _ := os.Stat(filepath.Join(dir, "Sample.bam"))
		lower, _ := os.Stat(filepath.Join(dir, "sample.bam"))
		if os.SameFile(upper, lower) {
			t.Skip("case-insensitive filesystem")
		}
	}
	resp, body := doJSON(t, http.DefaultClient, http.MethodPost, fx.baseURL+"/api/viewer/library-tracks", map[string]any{}, map[string]string{auth.APITokenHeader: fx.apiToken})
	if resp.StatusCode != 200 {
		t.Fatalf("tracks status=%d body=%v", resp.StatusCode, body)
	}
	groups, ok := body["groups"].([]any)
	if !ok {
		t.Fatalf("invalid groups %v", body)
	}
	paths := map[string]bool{}
	for _, raw := range groups {
		group := raw.(map[string]any)
		for _, track := range group["tracks"].([]any) {
			paths[track.(map[string]any)["path"].(string)] = true
		}
	}
	for _, dir := range []string{fx.libraryDir, filepath.Join(fx.libraryDir, "person")} {
		for _, name := range []string{"Sample.bam", "sample.bam"} {
			if !paths[filepath.Join(dir, name)] {
				t.Errorf("missing track %s", filepath.Join(dir, name))
			}
		}
	}
}
