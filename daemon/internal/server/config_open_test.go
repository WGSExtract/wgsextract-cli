package server

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/atomicfile"
)

func TestOpenConfigFileAllowsAtomicReplace(t *testing.T) {
	dir := t.TempDir()
	target, source := filepath.Join(dir, "config.toml"), filepath.Join(dir, "config.tmp")
	if err := os.WriteFile(target, []byte("setting = 'before'\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(source, []byte("setting = 'after'\n"), 0600); err != nil {
		t.Fatal(err)
	}
	f, err := openConfigFile(target)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := atomicfile.Replace(source, target); err != nil {
		t.Fatalf("save while config probe handle is open: %v", err)
	}
	old, err := io.ReadAll(f)
	if err != nil || string(old) != "setting = 'before'\n" {
		t.Fatalf("open reader: %q, %v", old, err)
	}
	current, err := os.ReadFile(target)
	if err != nil || string(current) != "setting = 'after'\n" {
		t.Fatalf("new reader: %q, %v", current, err)
	}
	if _, err := os.Stat(source); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("replacement source remains: %v", err)
	}
}
