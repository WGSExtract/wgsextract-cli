package server

import (
	"context"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"testing"
)

type cancelAtEOFReader struct{ cancel context.CancelFunc }

func (r cancelAtEOFReader) Read(p []byte) (int, error) {
	r.cancel()
	return copy(p, "new contents"), io.EOF
}

func TestNativeSaveCancelledAfterStreamDoesNotPublish(t *testing.T) {
	dir := t.TempDir()
	dest := filepath.Join(dir, "saved.txt")
	if err := os.WriteFile(dest, []byte("existing"), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	herr := saveArtifactStream(ctx, dest, cancelAtEOFReader{cancel}, false)
	if herr == nil || herr.Status != http.StatusRequestTimeout {
		t.Fatalf("save error = %v, want cancellation", herr)
	}
	data, err := os.ReadFile(dest)
	if err != nil || string(data) != "existing" {
		t.Fatalf("destination = %q, %v", data, err)
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 1 {
		t.Fatalf("partial files left: %v, %v", entries, err)
	}
}
