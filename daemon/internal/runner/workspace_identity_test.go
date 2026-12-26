package runner

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// ReFS may give the installed bundle, the workspace and the user's files the same
// 64-bit index. Setup must still copy the bundle into the workspace (#2995).
func TestWorkspaceSyncCopiesEntriesThatShareA64BitIndex(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	page := filepath.Join(source, "page.json")
	if err := os.WriteFile(page, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	prepare := func() string {
		t.Helper()
		root, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
		if err != nil {
			t.Fatal(err)
		}
		return root
	}
	root := prepare()
	state := filepath.Join(root, "state.json")
	if err := os.WriteFile(state, []byte("saved"), 0o600); err != nil {
		t.Fatal(err)
	}

	original := statWorkspaceEntry
	t.Cleanup(func() { statWorkspaceEntry = original })
	statWorkspaceEntry = func(path string, follow bool) (confined.FileMeta, error) {
		meta, err := original(path, follow)
		if err == nil {
			meta.Ino, meta.Ino128 = 7, "full-"+meta.FileIDText()
		}
		return meta, err
	}
	if err := os.WriteFile(page, []byte("new"), 0o600); err != nil {
		t.Fatal(err)
	}
	prepare()
	for path, want := range map[string]string{filepath.Join(root, "page.json"): "new", state: "saved"} {
		if got, err := os.ReadFile(path); err != nil || string(got) != want {
			t.Errorf("%s = %q, %v; want %q", filepath.Base(path), got, err, want)
		}
	}
	if same, err := bundleWorkspaceRootsSame(source, source); err != nil || !same {
		t.Errorf("one folder under one name: same = %v, %v", same, err)
	}
}
