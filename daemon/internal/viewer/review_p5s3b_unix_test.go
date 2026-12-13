//go:build !windows

package viewer

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

// P1 #7: A replacement FIFO at <fasta>.fai must never block ReferenceMetadata.
func TestReferenceMetadata_FIFODoesNotBlock(t *testing.T) {
	dir := t.TempDir()
	fasta := filepath.Join(dir, "ref.fa")
	fai := fasta + ".fai"
	if err := syscall.Mkfifo(fai, 0o600); err != nil {
		t.Skipf("mkfifo unavailable: %v", err)
	}

	done := make(chan error, 1)
	go func() {
		_, err := ReferenceMetadata(fasta)
		done <- err
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatalf("expected error reading FIFO .fai, got nil")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("ReferenceMetadata blocked on FIFO .fai")
	}

	_ = os.Remove(fai)
}
