package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestRunValidateBundle_ExitCodes(t *testing.T) {
	// Missing args -> exit 2.
	if code := runValidateBundle(nil); code != 2 {
		t.Fatalf("runValidateBundle(nil) = %d, want 2", code)
	}
	if code := runValidateBundle([]string{"--unknown"}); code != 2 {
		t.Fatalf("runValidateBundle(--unknown) = %d, want 2", code)
	}

	tmp := t.TempDir()
	bundle := filepath.Join(tmp, "b")
	if err := os.MkdirAll(bundle, 0o755); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(map[string]any{
		"id":          "cli-valid",
		"displayName": "CLI Valid",
		"summary":     "Summary",
		"pages": []any{
			map[string]any{
				"id":       "p1",
				"title":    "Page 1",
				"summary":  "Desc",
				"sections": []any{map[string]any{"id": "s1"}},
			},
		},
	})
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), raw, 0o644); err != nil {
		t.Fatal(err)
	}
	if code := runValidateBundle([]string{"--quiet", bundle}); code != 0 {
		t.Fatalf("runValidateBundle(valid) = %d, want 0", code)
	}
	if code := runValidateBundle([]string{filepath.Join(tmp, "does-not-exist")}); code != 1 {
		t.Fatalf("runValidateBundle(missing) = %d, want 1", code)
	}
}

func TestRunUninstallBundle_UsageAndNoWorkspace(t *testing.T) {
	if code := runUninstallBundle(nil); code != 1 {
		t.Fatalf("runUninstallBundle(nil) = %d, want 1", code)
	}
	tmp := t.TempDir()
	bundle := filepath.Join(tmp, "b")
	if err := os.MkdirAll(bundle, 0o755); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(map[string]any{
		"id":          "cli-uninstall",
		"displayName": "CLI Uninstall",
		"summary":     "Summary",
		"pages": []any{
			map[string]any{
				"id":       "p1",
				"title":    "Page 1",
				"summary":  "Desc",
				"sections": []any{map[string]any{"id": "s1"}},
			},
		},
	})
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), raw, 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", tmp)
	t.Setenv("XDG_DATA_HOME", filepath.Join(tmp, "data"))
	t.Setenv("LOCALAPPDATA", filepath.Join(tmp, "data"))
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "")
	if code := runUninstallBundle([]string{"--app-data-name", "cli-test-app", bundle}); code != 0 {
		t.Fatalf("runUninstallBundle(no-workspace) = %d, want 0", code)
	}
}
