package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStorageSummaryDeduplicatesExternalHardlinks(t *testing.T) {
	ws, out, logs := t.TempDir(), t.TempDir(), t.TempDir()
	a, b := filepath.Join(out, "a"), filepath.Join(logs, "b")
	if err := os.WriteFile(a, make([]byte, 4096), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(a, b); err != nil {
		t.Skipf("hardlinks unavailable: %v", err)
	}
	cfg := filepath.Join(ws, "config.toml")
	raw := "output_directory = " + mustJSON(t, out) + "\nlog_dir = " + mustJSON(t, logs) + "\n"
	if err := os.WriteFile(cfg, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	s, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: ws, ConfigFilePath: cfg})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	got := s.computeStorageSummary()
	if external := got.Total - got.AppData.Bytes - got.Runtime.Bytes - got.Workspace.Bytes; external != 4096 {
		t.Fatalf("external bytes=%d, want 4096", external)
	}
}
