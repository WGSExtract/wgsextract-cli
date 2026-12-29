package auth

import (
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestWriteFileAtomicallyReplacesConfigWithOpenReader(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.toml")
	if err := writeFileAtomically(path, []byte("old complete content"), 0o600); err != nil {
		t.Fatal(err)
	}
	f, _, err := confined.OpenRegularInDirNoFollow(dir, "config.toml", false)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := writeFileAtomically(path, []byte("new complete content"), 0o600); err != nil {
		t.Fatalf("save while reader holds config: %v", err)
	}
	old, err := io.ReadAll(f)
	if err != nil || string(old) != "old complete content" {
		t.Fatalf("open reader: %q, %v", old, err)
	}
	current, err := os.ReadFile(path)
	if err != nil || string(current) != "new complete content" {
		t.Fatalf("new reader: %q, %v", current, err)
	}
}
