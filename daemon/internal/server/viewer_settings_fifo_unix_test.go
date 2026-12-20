//go:build !windows

package server

import (
	"net/http"
	"os"
	"syscall"
	"testing"
	"time"
)

// P1 #7: A replacement FIFO at config.toml must fail closed immediately without blocking the handler.
func TestViewerSettings_FIFODoesNotBlock(t *testing.T) {
	fx := newViewerTestFixture(t, nil)
	if err := os.Remove(fx.configFile); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(fx.configFile, 0o600); err != nil {
		t.Skipf("mkfifo unavailable: %v", err)
	}
	defer os.Remove(fx.configFile)

	done := make(chan int, 1)
	go func() {
		r := fx.postJSON(t, "/api/viewer/open", viewerOpenRequest{
			Path:  fx.inputBAM,
			Locus: "chr1:1-4",
		}, fx.apiToken)
		_ = r.Body.Close()
		done <- r.StatusCode
	}()

	select {
	case status := <-done:
		if status != http.StatusInternalServerError {
			t.Fatalf("FIFO config.toml: got status=%d want 500", status)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("/api/viewer/open blocked on FIFO config.toml")
	}
}
