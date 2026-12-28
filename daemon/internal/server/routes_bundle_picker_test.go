package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestBundlePickerRejectsArchives(t *testing.T) {
	p := filepath.Join(t.TempDir(), "bundle.zip")
	if err := os.WriteFile(p, []byte("zip"), 0o600); err != nil {
		t.Fatal(err)
	}
	if isBundleFileOrDir(p) {
		t.Fatal("picker accepted archive unsupported by default loader")
	}
}
