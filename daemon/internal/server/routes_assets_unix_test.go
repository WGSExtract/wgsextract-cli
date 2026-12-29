//go:build !windows

package server

import (
	"net/http"
	"path/filepath"
	"syscall"
	"testing"
)

func TestVendorAssetFIFOReturnsNotFound(t *testing.T) {
	f := newViewerTestFixture(t, nil)
	path := filepath.Join(f.classicWebDir, "vendor", "bootstrap-icons", "pipe.css")
	if err := syscall.Mkfifo(path, 0o600); err != nil {
		t.Fatal(err)
	}
	resp, err := http.Get(f.baseURL + "/vendor/bootstrap-icons/pipe.css")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("FIFO status = %d, want 404", resp.StatusCode)
	}
}
