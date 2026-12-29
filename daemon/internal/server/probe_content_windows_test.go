//go:build windows

package server

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestProbeJunctionConfigCacheReuse(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "target")
	if err := os.Mkdir(target, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "config.toml"), []byte("setting = 'value'\n"), 0600); err != nil {
		t.Fatal(err)
	}
	junction := filepath.Join(dir, "junction")
	if output, err := exec.Command("cmd", "/c", "mklink", "/J", junction, target).CombinedOutput(); err != nil {
		t.Fatalf("mklink: %v: %s", err, output)
	}
	assertProbeConfigCacheReuse(t, filepath.Join(junction, "config.toml"))
}
