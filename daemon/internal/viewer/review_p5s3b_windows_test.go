//go:build windows

package viewer

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// P1 #6: On Windows, FileStore.GrantWithOptions and FileStore.Serve use strictShare=true so an
// active writer holding write access fails with 409 instead of serving deferred last-write timestamps.
func TestWindowsFileStore_ActiveWriterReturns409(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	f := filepath.Join(root, "sample.bam")
	if err := os.WriteFile(f, []byte("aaaa1111"), 0o600); err != nil {
		t.Fatal(err)
	}

	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles: []string{f},
		Roots:          []string{root},
		RootKey:        "k1",
	})
	if err != nil {
		t.Fatalf("initial GrantWithOptions: %v", err)
	}
	token := grant.Headers[strings.ToLower(TokenHeader)]

	// Hold an active writer handle (sharing read/write) on the file.
	ptr, err := syscall.UTF16PtrFromString(f)
	if err != nil {
		t.Fatal(err)
	}
	writerHandle, err := syscall.CreateFile(
		ptr,
		syscall.GENERIC_WRITE,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE,
		nil,
		syscall.OPEN_EXISTING,
		syscall.FILE_ATTRIBUTE_NORMAL,
		0,
	)
	if err != nil {
		t.Fatalf("CreateFile writer: %v", err)
	}
	defer syscall.CloseHandle(writerHandle)

	// Serve must reject active writer with 409 Conflict.
	req := httptest.NewRequest(http.MethodGet, grant.URLs[f], nil)
	req.Header.Set(TokenHeader, token)
	rec := httptest.NewRecorder()
	serveErr := store.Serve(rec, req, grant.URLs[f], []string{root}, "k1")
	if serveErr == nil || serveErr.Status != http.StatusConflict {
		t.Fatalf("Serve while active writer holds file: got %+v, want 409", serveErr)
	}

	// GrantWithOptions must also reject active writer with 409 Conflict.
	_, gerr := store.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles: []string{f},
		Roots:          []string{root},
		RootKey:        "k1",
	})
	var herr *auth.HTTPError
	if !errors.As(gerr, &herr) || herr.Status != http.StatusConflict {
		t.Fatalf("GrantWithOptions while active writer holds file: got %v, want 409", gerr)
	}
}
