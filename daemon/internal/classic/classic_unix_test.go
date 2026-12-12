//go:build !windows

package classic

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestConfinedReferenceProbeDoesNotHangOnFIFO(t *testing.T) {
	dir := t.TempDir()
	sub := filepath.Join(dir, "ref")
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}
	fifo := filepath.Join(sub, "cytobands_hg38.tsv")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}
	root, err := confined.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()

	done := make(chan int64, 1)
	go func() {
		done <- confinedRegularFileBytes(root, "ref/cytobands_hg38.tsv")
	}()
	select {
	case got := <-done:
		if got != 0 {
			t.Fatalf("expected 0 bytes for FIFO, got %d", got)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("confinedRegularFileBytes hung on FIFO")
	}
}
