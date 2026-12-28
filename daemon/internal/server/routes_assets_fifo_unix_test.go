//go:build !windows

package server

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestIndexAvailabilityDoesNotOpenFIFO(t *testing.T) {
	root := t.TempDir()
	p := filepath.Join(root, "index.html")
	if err := syscall.Mkfifo(p, 0o600); err != nil {
		t.Fatal(err)
	}
	reader, err := confined.OpenRoot(root)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	s := &Server{nextRoot: reader, classicWebRoot: reader}
	done := make(chan bool, 1)
	go func() { done <- s.hasNextIndex() || s.hasClassicIndex() }()
	select {
	case available := <-done:
		if available {
			t.Fatal("FIFO reported as an available index")
		}
	case <-time.After(time.Second):
		// Release a buggy blocking open before failing.
		f, err := os.OpenFile(p, os.O_RDWR, 0)
		if err == nil {
			defer f.Close()
		}
		<-done
		t.Fatal("index availability blocked opening FIFO")
	}
}
