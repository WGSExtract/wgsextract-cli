package server

import (
	"context"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The picker is responsible for confirming replacement; this exercises only
// the daemon's staging and rename, not the native dialog.
func TestNativeSaveReplacesExistingFile(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	dest := filepath.Join(dir, "saved.txt")
	const original = "existing contents longer than replacement"
	if err := os.WriteFile(dest, []byte(original), 0o600); err != nil {
		t.Fatal(err)
	}
	// Stat the open handle to capture Windows identity before the path changes.
	originalFile, err := os.Open(dest)
	if err != nil {
		t.Fatal(err)
	}
	before, err := originalFile.Stat()
	closeErr := originalFile.Close()
	if err != nil {
		t.Fatal(err)
	}
	if closeErr != nil {
		t.Fatal(closeErr)
	}
	src := strings.NewReader("replacement")
	reads := 0
	reader := artifactSaveReadFunc(func(p []byte) (int, error) {
		reads++
		data, err := os.ReadFile(dest)
		if err != nil || string(data) != original {
			t.Fatalf("destination during read %d = %q, %v; want original contents", reads, data, err)
		}
		// Force another callback after the helper has written a chunk.
		return src.Read(p[:min(len(p), 4)])
	})
	if herr := saveArtifactStream(t.Context(), dest, reader, false); herr != nil {
		t.Fatalf("native replacement failed: %v", herr)
	}
	if reads < 2 {
		t.Fatalf("stream reads = %d; want a check after the first chunk", reads)
	}
	data, err := os.ReadFile(dest)
	if err != nil || string(data) != "replacement" {
		t.Fatalf("destination = %q, %v; want replacement", data, err)
	}
	after, err := os.Stat(dest)
	if err != nil {
		t.Fatal(err)
	}
	if os.SameFile(before, after) {
		t.Fatal("native save rewrote the existing file instead of publishing the staged file")
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 1 || entries[0].Name() != "saved.txt" {
		t.Fatalf("unexpected files after replacement: %v, %v", entries, err)
	}
}

type artifactSaveReadFunc func([]byte) (int, error)

func (read artifactSaveReadFunc) Read(p []byte) (int, error) {
	return read(p)
}

func TestNativeSavePartialReadErrorLeavesExistingFile(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	dest := filepath.Join(dir, "saved.txt")
	const original = "existing contents"
	if err := os.WriteFile(dest, []byte(original), 0o600); err != nil {
		t.Fatal(err)
	}
	// Stat the open handle to capture Windows identity before the path changes.
	originalFile, err := os.Open(dest)
	if err != nil {
		t.Fatal(err)
	}
	before, err := originalFile.Stat()
	closeErr := originalFile.Close()
	if err != nil {
		t.Fatal(err)
	}
	if closeErr != nil {
		t.Fatal(closeErr)
	}
	reads := 0
	reader := artifactSaveReadFunc(func(p []byte) (int, error) {
		reads++
		data, err := os.ReadFile(dest)
		if err != nil || string(data) != original {
			t.Fatalf("destination during read %d = %q, %v; want original contents", reads, data, err)
		}
		if reads == 1 {
			return copy(p, "first chunk"), nil
		}
		// A reader may return bytes and an error in the same call.
		return copy(p, "partial chunk"), io.ErrUnexpectedEOF
	})
	herr := saveArtifactStream(t.Context(), dest, reader, false)
	if herr == nil || herr.Status != http.StatusInternalServerError {
		t.Fatalf("save error = %v; want stream failure", herr)
	}
	if reads != 2 {
		t.Fatalf("stream reads = %d; want two reads ending in a partial-read error", reads)
	}
	data, err := os.ReadFile(dest)
	if err != nil || string(data) != original {
		t.Fatalf("destination after read error = %q, %v; want original contents", data, err)
	}
	after, err := os.Stat(dest)
	if err != nil {
		t.Fatal(err)
	}
	if !os.SameFile(before, after) {
		t.Fatal("failed save replaced the existing file")
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 1 || entries[0].Name() != "saved.txt" {
		t.Fatalf("unexpected files after read error: %v, %v", entries, err)
	}
}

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
